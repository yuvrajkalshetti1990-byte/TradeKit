"""C6 supervised single-leg LIVE validation gate — TEMPORARY. BRANCH-ONLY.

Branch: ``c6-single-leg-live-validation``. This module does not exist on ``main``
and MUST NOT be merged into it. It exists to collect runtime evidence for the last
open item in ``docs/BLOCKER_SINGLE_LEG_LIVE_RECONCILIATION.md``:

    [ ] A supervised LIVE session with openingTradeMode = CE_ONLY on one side.

WHAT IT IS NOT
--------------
It is NOT a lifting of ``SINGLE_LEG_LIVE_BLOCKED``. That guard still stands in
``ExecutionService.execute_entry`` and still fails closed with the same error code,
the same blocker list and the same message. This module can do exactly one thing:
narrow the guard's rejection for a deliberately tiny, operator-authorized,
supervised window.

    NORMAL                 -> C6_SINGLE_LEG_LIVE = BLOCKED
                              (every LIVE CE_ONLY / PE_ONLY entry rejected)
    SUPERVISED_VALIDATION  -> CE_ONLY / PE_ONLY permitted ONLY while every
                              validation constraint below holds; anything else is
                              rejected by the SAME guard.

AUTHORIZATION
-------------
Deployment of this branch is NOT authorization. A mistaken deploy leaves the gate
in ``BLOCKED`` — identical to ``main``. Authorization is an explicit, in-process,
phrase-gated act:

    POST /api/v1/live/c6-single-leg-validation/authorize
        {"phrase": "<AUTHORIZATION_PHRASE>", "operator": "...", "reason": "..."}

Deliberate properties:

* **Process memory only.** Not the DB (operator instruction), not a config file,
  not an env var, not a UI switch. A ``pm2 restart``, a redeploy or a crash drops
  authorization back to BLOCKED. The unsafe state cannot survive anything.
* **Not reachable from trading configuration.** No strategy/config field, no
  ``openingTradeMode`` value and no execution-mode change can set it. The only
  writer is the explicit route with the exact phrase.
* **Fail closed everywhere.** Unknown shape, unreadable lots, unreadable runner
  state, any exception -> BLOCKED.
* **Bounded.** Authorization expires on its own after ``AUTH_TTL_SEC``, so a
  forgotten session closes itself.

The gate NEVER weakens any other LIVE control. It runs at the same point the old
hard block ran — before ``_live_entry``, therefore before the readiness gate, the
kill switch, capability, broker session, risk, reconciliation and any leg
construction. Everything it lets past still has to satisfy every one of those.
"""
from __future__ import annotations

import logging
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ── Public status vocabulary (the two values §6 of the validation plan names) ──
STATUS_BLOCKED = "BLOCKED"
STATUS_SUPERVISED_VALIDATION = "SUPERVISED_VALIDATION"

#: Exact phrase the operator must send. Long and unambiguous on purpose — it cannot
#: be typed by accident and it cannot be produced by any config value.
AUTHORIZATION_PHRASE = "AUTHORIZE C6 SUPERVISED SINGLE LEG LIVE VALIDATION"

#: Supervised means supervised: one lot, one strike, one open position.
MAX_VALIDATION_LOTS = 1

#: Authorization self-expires after 60 minutes. A supervised test is minutes; this is
#: a backstop for an operator who forgets to revoke, not a working window. Re-authorize
#: (same phrase) to extend if a session genuinely runs longer.
AUTH_TTL_SEC = 60 * 60

_VALID_SHAPES = ("CE", "PE")

# Blocker reason codes (stable strings — they appear in logs and in the API).
REASON_NOT_AUTHORIZED = "C6_VALIDATION_NOT_AUTHORIZED"
REASON_INVALID_SHAPE = "C6_VALIDATION_INVALID_SHAPE"
REASON_LOT_LIMIT = "C6_VALIDATION_LOT_LIMIT_EXCEEDED"
REASON_LOTS_UNKNOWN = "C6_VALIDATION_LOTS_UNKNOWN"
REASON_CONCURRENT = "C6_VALIDATION_CONCURRENT_POSITION"
REASON_STATE_UNREADABLE = "C6_VALIDATION_STATE_UNREADABLE"

# Process-memory authorization record. Intentionally NOT persisted anywhere.
_auth: dict[str, Any] = {
    "authorized": False,
    "operator": None,
    "authorizedAt": None,
    "expiresAt": None,
    "reason": None,
    "revokedBy": None,
    "revokedAt": None,
}

_sha_cache: str | None = None


# ── Build identity ────────────────────────────────────────────────────────────
def git_sha() -> str:
    """Short SHA of the deployed build, for the validation log lines. Best effort —
    an unknown SHA never blocks or enables anything."""
    global _sha_cache
    if _sha_cache is not None:
        return _sha_cache
    try:
        repo = Path(__file__).resolve().parents[3]
        _sha_cache = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5, check=True).stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001 — diagnostics only
        _sha_cache = "unknown"
    return _sha_cache


# ── Authorization ─────────────────────────────────────────────────────────────
def _expired() -> bool:
    exp = _auth.get("_expires_monotonic")
    return exp is None or time.monotonic() >= exp


def is_authorized() -> bool:
    """True ONLY while a live, unexpired operator authorization is held in this
    process. Fail-closed on any fault."""
    try:
        return bool(_auth.get("authorized")) and not _expired()
    except Exception:  # noqa: BLE001
        return False


def status() -> str:
    """``BLOCKED`` or ``SUPERVISED_VALIDATION`` — the value §6 requires on a
    read-only surface so nobody has to read source to know the state."""
    return STATUS_SUPERVISED_VALIDATION if is_authorized() else STATUS_BLOCKED


def authorization_state() -> dict[str, Any]:
    """Read-only snapshot for the readiness/diagnostic surface."""
    active = is_authorized()
    return {
        "status": status(),
        "authorized": active,
        "operator": _auth.get("operator"),
        "authorizedAt": _auth.get("authorizedAt"),
        "expiresAt": _auth.get("expiresAt"),
        "reason": _auth.get("reason"),
        "revokedBy": _auth.get("revokedBy"),
        "revokedAt": _auth.get("revokedAt"),
        "expired": bool(_auth.get("authorized")) and not active,
        "branch": "c6-single-leg-live-validation",
        "gitSha": git_sha(),
        "constraints": {
            "maxLots": MAX_VALIDATION_LOTS,
            "maxConcurrentPositions": 1,
            "maxStrikes": 1,
            "shapes": list(_VALID_SHAPES),
            "authTtlSec": AUTH_TTL_SEC,
        },
        "note": ("TEMPORARY validation branch. SINGLE_LEG_LIVE_BLOCKED still stands on "
                 "main and is still enforced here whenever status != "
                 "SUPERVISED_VALIDATION."),
    }


def authorize(*, phrase: Any, operator: Any, reason: Any) -> dict[str, Any]:
    """Grant supervised validation authorization for this process. Raises
    ``ValueError`` (nothing granted) on a wrong phrase or missing audit fields."""
    if not isinstance(phrase, str) or phrase.strip() != AUTHORIZATION_PHRASE:
        logger.error("C6_VALIDATION_AUTH_REJECTED | reason=BAD_PHRASE | operator=%r", operator)
        raise ValueError("INVALID_AUTHORIZATION:phrase_mismatch")
    op = str(operator).strip() if operator is not None else ""
    if not op:
        raise ValueError("INVALID_AUTHORIZATION:operator_required")
    rsn = str(reason).strip() if reason is not None else ""
    if not rsn:
        raise ValueError("INVALID_AUTHORIZATION:reason_required")

    now = datetime.now(timezone.utc)
    _auth.update({
        "authorized": True,
        "operator": op,
        "authorizedAt": now.isoformat(),
        "expiresAt": datetime.fromtimestamp(now.timestamp() + AUTH_TTL_SEC,
                                            tz=timezone.utc).isoformat(),
        "reason": rsn,
        "revokedBy": None,
        "revokedAt": None,
        "_expires_monotonic": time.monotonic() + AUTH_TTL_SEC,
    })
    logger.critical(
        "C6_SINGLE_LEG_VALIDATION_AUTHORIZED | status=%s | operator=%s | reason=%s | "
        "ttlSec=%d | maxLots=%d | gitSha=%s",
        status(), op, rsn, AUTH_TTL_SEC, MAX_VALIDATION_LOTS, git_sha())
    return authorization_state()


def revoke(*, operator: Any = None) -> dict[str, Any]:
    """Return the process to BLOCKED immediately. Always succeeds."""
    _auth.update({
        "authorized": False,
        "revokedBy": str(operator).strip() if operator is not None else "unspecified",
        "revokedAt": datetime.now(timezone.utc).isoformat(),
        "_expires_monotonic": None,
    })
    logger.critical("C6_SINGLE_LEG_VALIDATION_REVOKED | status=%s | operator=%s",
                    status(), _auth["revokedBy"])
    return authorization_state()


# ── The decision (pure) ───────────────────────────────────────────────────────
def evaluate_entry(*, option_type: Any, lots: Any, label: Any,
                   open_strike_labels: Any) -> dict[str, Any]:
    """PURE validation-constraint evaluation. No I/O, no runner, no broker.

    Returns ``{"allowed": bool, "blockers": [...], "shape", "lots", "label",
    "openPositions"}``. ``allowed`` is True ONLY when authorization is held AND
    every supervised constraint holds. Every other outcome is a rejection —
    including anything indeterminate.
    """
    shape = getattr(option_type, "value", option_type)
    blockers: list[str] = []

    if not is_authorized():
        blockers.append(REASON_NOT_AUTHORIZED)
    if shape not in _VALID_SHAPES:
        blockers.append(REASON_INVALID_SHAPE)
    if not isinstance(lots, int) or isinstance(lots, bool):
        blockers.append(REASON_LOTS_UNKNOWN)
    elif lots < 1 or lots > MAX_VALIDATION_LOTS:
        blockers.append(REASON_LOT_LIMIT)

    if open_strike_labels is None:
        blockers.append(REASON_STATE_UNREADABLE)
        open_labels: list[str] = []
    else:
        open_labels = [str(getattr(x, "value", x)) for x in open_strike_labels]
        if open_labels:
            # One live position, one strike, one at a time. Any already-open
            # strategy position — same strike or not, straddle or single leg —
            # ends this entry's eligibility.
            blockers.append(REASON_CONCURRENT)

    return {
        "allowed": not blockers,
        "blockers": blockers,
        "shape": shape if shape in _VALID_SHAPES else str(shape),
        "lots": lots,
        "label": str(getattr(label, "value", label)),
        "openPositions": open_labels,
        "status": status(),
        "gitSha": git_sha(),
    }


# ── The decision (runner-fed, fail-closed) ────────────────────────────────────
def decide_single_leg_entry(runner: Any, *, option_type: Any, label: Any,
                            is_long: bool) -> dict[str, Any]:
    """Gather the runtime facts ``evaluate_entry`` needs and evaluate them.

    Lot size comes from ``resolve_lots`` — the SAME authority ``_build_live_legs``
    uses to size the real order, so the constraint is checked against the quantity
    that would actually be sent, never against a config field read separately.
    Open positions come from the runner's active strategy trades. Any read fault
    yields a rejection (``None`` propagated into the pure evaluator), never a pass.
    """
    try:
        from app.strategy.config import resolve_lots
        lots: Any = int(resolve_lots(runner.config, label, is_long))
    except Exception as exc:  # noqa: BLE001 — fail closed
        logger.error("C6_VALIDATION_LOTS_UNREADABLE | %s", type(exc).__name__)
        lots = None

    try:
        open_labels: Any = [t.strike_label for t in runner.state.active_trades
                            if getattr(t, "is_active", False)]
    except Exception as exc:  # noqa: BLE001 — fail closed
        logger.error("C6_VALIDATION_ACTIVE_TRADES_UNREADABLE | %s", type(exc).__name__)
        open_labels = None

    decision = evaluate_entry(option_type=option_type, lots=lots, label=label,
                              open_strike_labels=open_labels)
    if decision["allowed"]:
        log_validation_entry(decision, is_long=is_long)
    return decision


def log_validation_entry(decision: dict[str, Any], *, is_long: bool) -> None:
    """The unmistakable marker required by §7 for a permitted validation entry."""
    logger.critical(
        "C6_SINGLE_LEG_VALIDATION | mode=LIVE | shape=%s_ONLY | side=%s | strike=%s | "
        "lots=%s | validationMode=%s | gitSha=%s",
        decision.get("shape"), "LONG" if is_long else "SHORT", decision.get("label"),
        decision.get("lots"), STATUS_SUPERVISED_VALIDATION, git_sha())


def log_validation_exit(runner: Any, kwargs: dict[str, Any]) -> None:
    """§7 exit marker. Best-effort and fully guarded: an exit must NEVER be delayed,
    altered or blocked by logging. Reads the open trade's recorded shape (the
    immutable contract) — it does not re-derive shape from config."""
    try:
        trade_id = kwargs.get("trade_id")
        trade = next((t for t in runner.state.active_trades
                      if getattr(t, "trade_id", None) == trade_id), None)
        shape = getattr(getattr(trade, "option_type", None), "value", None)
        if shape not in _VALID_SHAPES:
            return
        side = "LONG" if getattr(trade, "direction", None) in ("LONG", "Long") or \
            getattr(getattr(trade, "direction", None), "value", None) == "LONG" else "SHORT"
        logger.critical(
            "C6_SINGLE_LEG_VALIDATION_EXIT | shape=%s_ONLY | side=%s | strike=%s | "
            "tradeId=%s | reason=%s | gitSha=%s",
            shape, side, str(getattr(getattr(trade, "strike_label", None), "value",
                                     kwargs.get("label"))),
            trade_id, kwargs.get("exit_reason"), git_sha())
    except Exception:  # noqa: BLE001 — logging must never affect an exit
        pass
