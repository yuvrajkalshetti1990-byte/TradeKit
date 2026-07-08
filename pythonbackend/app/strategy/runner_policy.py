"""
Runner policy constants + pure gating helpers (moved verbatim from
strategy_runner module scope in Phase 7 so Tick/Bar/Entry/Exit collaborators
can share them without importing the runner). strategy_runner re-imports these
names, so existing importers (tests, routes) are unchanged.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.strategy.utils import MARKET_TZ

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

TIMED_ENTRY_WINDOW_SECONDS: int = 7

TICK_STALE_WARN_SEC: int = 30          # per-symbol "stale" warning threshold (matches health endpoint)

WS_RECONNECT_STALE_SEC: int = 120      # all/majority subscribed stale beyond this → reconnect

WS_RECONNECT_COOLDOWN_SEC: int = 120   # minimum gap between reconnect attempts (anti-spam)

TICK_TRADE_BLOCK_SEC: int = 60         # CE or PE tick older than this → freeze trading for that strike

def _is_within_timed_entry_window(
    now: datetime,
    start_time_str: str,
    window_seconds: int = TIMED_ENTRY_WINDOW_SECONDS,
) -> bool:
    """Return True only when *now* is at-or-after start_time_str and within
    window_seconds of it.  Used exclusively to gate the ignore_logic bypass path;
    normal signal entries are unaffected."""
    ist = now.astimezone(MARKET_TZ) if now.tzinfo else now
    clean = start_time_str.replace(":", "")
    start_h, start_m = (int(clean[:2]), int(clean[2:4])) if len(clean) >= 4 else (9, 15)
    now_secs = ist.hour * 3600 + ist.minute * 60 + ist.second
    start_secs = start_h * 3600 + start_m * 60
    return start_secs <= now_secs <= start_secs + window_seconds

