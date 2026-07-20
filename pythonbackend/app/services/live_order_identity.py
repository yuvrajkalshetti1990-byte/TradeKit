"""Live-order identity helpers — pure functions over live_orders rows.

Leaf module (issue #87): _leg_of/_intent_of lived in live_fill_bridge and were
imported cross-module by live_lifecycle_runtime, adding an edge to the
exec-execution SCC. They are pure dict readers with zero dependencies, so they
belong in a leaf both sides import. Verbatim moves — no behavior change.
"""
from __future__ import annotations

from typing import Any


def _leg_of(order: dict[str, Any]) -> str:
    """CE / PE for a live_orders row (from correlation_id suffix, then broker_symbol)."""
    corr = str(order.get("correlation_id") or "")
    if corr.endswith("_CE"):
        return "CE"
    if corr.endswith("_PE"):
        return "PE"
    sym = str(order.get("broker_symbol") or "").upper()
    if sym.endswith("CE"):
        return "CE"
    if sym.endswith("PE"):
        return "PE"
    return order.get("id", "")  # unique fallback so legs never collide


def _intent_of(order: dict[str, Any]) -> str:
    gid = str(order.get("straddle_group_id") or "")
    if "_EXIT_" in gid:
        return "EXIT"
    if "_ENTRY_" in gid:
        return "ENTRY"
    return "UNKNOWN"
