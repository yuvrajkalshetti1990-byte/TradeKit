"""LIVE-24 (24G) — Execution-level state machine (pure, no runtime dependencies).

A LIVE *execution* is one strategy action (a CE+PE straddle entry, then its exit)
tracked by a single ``execution_id``. This is a HIGHER level than the per-order
state machine in ``db.live_models`` (LIVE_ORDER_TRANSITIONS): one execution owns
two broker legs, one trades row, and a timeline of ``execution_events``.

This module mirrors the LIVE_ORDER_TRANSITIONS *pattern* (frozen transition map +
pure validator) but is DELIBERATELY separate — do NOT merge the two. The order
machine answers "what may this broker order do next?"; this machine answers "where
is the position/execution in its lifecycle?".

Pure module: no DB, no broker, no I/O. Import-safe from anywhere.
"""
from __future__ import annotations

from enum import Enum


class ExecutionState(str, Enum):
    """Lifecycle of a single LIVE execution (execution_id-scoped)."""

    ENTRY_REQUESTED = "ENTRY_REQUESTED"        # execution_id minted, entry requested
    BROKER_SUBMITTING = "BROKER_SUBMITTING"    # legs being transmitted to the broker
    BROKER_ACKNOWLEDGED = "BROKER_ACKNOWLEDGED"  # BOTH legs ACKNOWLEDGED by the broker
    POSITION_OPEN = "POSITION_OPEN"            # trades row created + legs linked
    POSITION_CLOSING = "POSITION_CLOSING"      # exit legs sent, close not yet booked
    POSITION_CLOSED = "POSITION_CLOSED"        # exit fills booked → realized P&L
    RECONCILED = "RECONCILED"                  # verified consistent vs broker truth
    FAILED = "FAILED"                          # any fail-closed outcome / orphan


# Terminal states have no *forward* transition (except escalation to FAILED, which
# is allowed from ANY non-terminal state, mirroring the order machine's RECON rule).
EXECUTION_TRANSITIONS: dict[ExecutionState, set[ExecutionState]] = {
    ExecutionState.ENTRY_REQUESTED: {ExecutionState.BROKER_SUBMITTING},
    ExecutionState.BROKER_SUBMITTING: {ExecutionState.BROKER_ACKNOWLEDGED},
    ExecutionState.BROKER_ACKNOWLEDGED: {ExecutionState.POSITION_OPEN},
    ExecutionState.POSITION_OPEN: {ExecutionState.POSITION_CLOSING,
                                   ExecutionState.RECONCILED},
    ExecutionState.POSITION_CLOSING: {ExecutionState.POSITION_CLOSED},
    ExecutionState.POSITION_CLOSED: {ExecutionState.RECONCILED},
    # RECONCILED is normally terminal, but broker-truth recovery may re-open a
    # FAILED execution to RECONCILED (see below); RECONCILED itself does not
    # transition onward.
    ExecutionState.RECONCILED: set(),
    # FAILED may be RECOVERED to RECONCILED by broker-truth recovery (24F) — the
    # ONLY forward edge out of FAILED, and only from verified broker truth.
    ExecutionState.FAILED: {ExecutionState.RECONCILED},
}

# States from which an escalation to FAILED is always permitted (fail-closed).
_NON_TERMINAL_TO_FAILED = {
    ExecutionState.ENTRY_REQUESTED,
    ExecutionState.BROKER_SUBMITTING,
    ExecutionState.BROKER_ACKNOWLEDGED,
    ExecutionState.POSITION_OPEN,
    ExecutionState.POSITION_CLOSING,
    ExecutionState.POSITION_CLOSED,
}

_ALL_STATES = frozenset(ExecutionState)


def _coerce(state: ExecutionState | str | None) -> ExecutionState | None:
    if state is None:
        return None
    if isinstance(state, ExecutionState):
        return state
    try:
        return ExecutionState(str(state))
    except ValueError:
        return None


def is_valid_execution_transition(
    old: ExecutionState | str | None, new: ExecutionState | str
) -> bool:
    """Pure check. Rules:

      * A None/empty ``old`` only permits ENTRY_REQUESTED (the initial state).
      * FAILED is reachable from ANY non-terminal state (fail-closed escalation).
      * RECONCILED is reachable from POSITION_CLOSED (normal) and from FAILED
        (broker-truth recovery only).
      * Otherwise ``new`` must be in EXECUTION_TRANSITIONS[old].
    """
    new_s = _coerce(new)
    if new_s is None or new_s not in _ALL_STATES:
        return False
    old_s = _coerce(old)
    if old is None or old == "":
        return new_s == ExecutionState.ENTRY_REQUESTED
    if old_s is None:
        return False
    if new_s == ExecutionState.FAILED and old_s in _NON_TERMINAL_TO_FAILED:
        return True
    return new_s in EXECUTION_TRANSITIONS.get(old_s, set())


class InvalidExecutionTransition(ValueError):
    """Raised by ``validate_execution_transition`` for a disallowed state change."""


def validate_execution_transition(
    old: ExecutionState | str | None, new: ExecutionState | str
) -> None:
    if not is_valid_execution_transition(old, new):
        raise InvalidExecutionTransition(f"INVALID_EXECUTION_TRANSITION {old} -> {new}")
