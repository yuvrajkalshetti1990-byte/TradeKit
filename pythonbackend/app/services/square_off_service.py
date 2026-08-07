"""Operator-initiated Square Off All.

Flattens open PAPER/LIVE positions on demand WITHOUT stopping the engine — the gap
that left the dashboard button hardcoded `disabled` ("backend ownership pending").

Deliberately NOT a new close path. It delegates to the runner's existing
``_mtm_squareoff_scope``, which is the only square-off routine in the codebase that
already:

  * covers BOTH auto-strategy trades and manual/QTP rows (SINGLE_LEG per-id and
    STRADDLE/legacy deduped by label+direction);
  * guards against booking an exit at a zero/unavailable price on both branches
    (``MARKET_PRICE_UNAVAILABLE`` for strategy, ``resolve_manual_ltp() is None``
    skip for manual) — the §2 Safety-layer rule;
  * routes LIVE through ``_live_squareoff_row`` so a real broker position is
    actually flattened;
  * reports partial failure instead of swallowing it.

``ExitCoordinator._square_off_all`` is intentionally NOT used and NOT modified: it is
strategy-only, has no zero-price guard, and returns None. It stays owned by the
engine-stop path.

Scope mapping is the operator's vocabulary → the supervisor's:
    ALL      → "account"   (strategy + manual/QTP)
    STRATEGY → "strategy"  (auto strategy trades only; manual left open)
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

VALID_SCOPES = ("ALL", "STRATEGY")

_SCOPE_MAP = {"ALL": "account", "STRATEGY": "strategy"}

# Recorded on manual/QTP rows closed by this path. MTM's own defaults are left
# untouched; an operator square-off must never be filed as an MTM halt.
_OPERATOR_EXIT_REASON = "OPERATOR_SQUARE_OFF"


class SquareOffError(Exception):
    """Raised with a stable machine code the route maps to an HTTP status."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def square_off_all(runner: Any, scope: str) -> dict[str, Any]:
    """Square off open positions for one runner. Engine keeps running.

    Returns the supervisor's counts plus the routing mode and an honest
    ``resultSemantics`` marker. Raises SquareOffError for operator-fixable states.
    """
    scope_upper = (scope or "ALL").upper()
    if scope_upper not in VALID_SCOPES:
        raise SquareOffError(
            "INVALID_SCOPE",
            f"scope must be one of {', '.join(VALID_SCOPES)} (got {scope!r}).",
        )

    if runner is None:
        raise SquareOffError(
            "ENGINE_NOT_RUNNING",
            "Engine is not running — there is no runtime position state to square off.",
        )
    if not getattr(runner.state, "engine_running", False):
        raise SquareOffError(
            "ENGINE_NOT_RUNNING",
            "Engine is not running — start the engine before squaring off.",
        )

    try:
        is_live = bool(runner._selected_is_live())
    except Exception:
        # Fail CLOSED on an unreadable routing mode: reporting a LIVE flatten as a
        # completed PAPER close would be a lie about real money.
        raise SquareOffError(
            "MODE_UNREADABLE",
            "Cannot determine PAPER/LIVE routing mode — refusing to square off.",
        )

    counts = await runner._mtm_squareoff_scope(
        _SCOPE_MAP[scope_upper],
        _OPERATOR_EXIT_REASON,
        manual_single_exit_reason=_OPERATOR_EXIT_REASON,
        manual_matching_exit_reason=_OPERATOR_EXIT_REASON,
        log_event="OPERATOR_SQUAREOFF_ALL",
    )

    # LIVE closes are booked from broker fills by the poller, not here. Saying
    # "closed" would claim a settled position we have not been told about yet.
    semantics = "EXIT_SUBMITTED" if is_live else "CLOSED"

    result = {
        "index": getattr(runner, "index_name", None),
        "scope": scope_upper,
        "mode": "LIVE" if is_live else "PAPER",
        "resultSemantics": semantics,
        "strategyClosed": counts.get("strategy_closed", 0),
        "strategyFailed": counts.get("strategy_failed", 0),
        "manualClosed": counts.get("manual_closed", 0),
        "manualSkipped": counts.get("manual_skipped", 0),
        "isPartial": bool(counts.get("is_partial", False)),
    }
    logger.warning(
        "OPERATOR_SQUAREOFF_ALL_RESULT | index=%s | scope=%s | mode=%s | semantics=%s | "
        "strategy_closed=%d | strategy_failed=%d | manual_closed=%d | manual_skipped=%d | partial=%s",
        result["index"], scope_upper, result["mode"], semantics,
        result["strategyClosed"], result["strategyFailed"],
        result["manualClosed"], result["manualSkipped"], result["isPartial"],
    )
    return result
