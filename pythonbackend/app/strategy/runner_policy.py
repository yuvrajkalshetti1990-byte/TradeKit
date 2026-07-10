"""
Runner policy constants + pure gating helpers (moved verbatim from
strategy_runner module scope in Phase 7 so Tick/Bar/Entry/Exit collaborators
can share them without importing the runner). strategy_runner re-imports these
names, so existing importers (tests, routes) are unchanged.
"""

from __future__ import annotations

from typing import Any

_SCOPE_SLOTS = ("s1", "s2", "s3", "s4", "s5")


def _configured_scope_labels(leg: Any) -> str:
    """Human-readable list of selected scope labels for a leg, e.g. 'S3' or 'S2,S4'."""
    return ",".join(s.upper() for s in _SCOPE_SLOTS if getattr(leg.scope, s, False)) or "NONE"

def is_label_allowed_for_direction(label_value: str, is_long: bool, config: Any) -> tuple[bool, str]:
    """Generic, label-agnostic strategy-scope gate.

    Returns (allowed, configured_scope_str). SHORT entries consult the SHORT leg
    scope only; LONG entries consult the LONG leg scope only — they never read each
    other's scope. When a leg's restrict_scope is True (the default and the meaning
    of selecting specific strikes), an entry is allowed ONLY if its label is in that
    leg's selected scope. When restrict_scope is False the leg is unrestricted by
    config and scope is not enforced (the user's explicit setting).

    This is the single source of truth used by the final pre-create guard in
    _execute_entry, so no S1..S5 label can create a trade outside its selected scope
    via ANY entry path (signal, forced/timed/ignore, backfill, or direct).
    """
    leg = config.long if is_long else config.short
    if not getattr(leg, "restrict_scope", True):
        return True, "UNRESTRICTED"
    return bool(leg.scope.is_in_scope(label_value)), _configured_scope_labels(leg)

TICK_STALE_WARN_SEC: int = 30          # per-symbol "stale" warning threshold (matches health endpoint)

WS_RECONNECT_STALE_SEC: int = 120      # all/majority subscribed stale beyond this → reconnect

WS_RECONNECT_COOLDOWN_SEC: int = 120   # minimum gap between reconnect attempts (anti-spam)

TICK_TRADE_BLOCK_SEC: int = 60         # CE or PE tick older than this → freeze trading for that strike

# The timed-entry window helper (_is_within_timed_entry_window,
# TIMED_ENTRY_WINDOW_SECONDS=7) was REMOVED in LIVE-25: market-open entry timing
# is owned exclusively by app/strategy/market_open_entry_service.py
# (MarketOpenEntryService — arms at start_time incl. seconds, waits
# MARKET_OPEN_TICK_WAIT_SEC for valid session ticks). No dual pipelines.

