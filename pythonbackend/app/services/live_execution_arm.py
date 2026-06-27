"""LIVE-12 — persisted server-side LIVE execution ARM state (single authority).

Replaces the former ``ZERODHA_LIVE_EXECUTION_ENABLED`` env flag with a persisted,
operator-controlled, restart-surviving arm state. This is the "Server Arm State"
concern: "this host is intentionally allowed to send real broker orders" — a
SEPARATE concern from Operator Authorization ("intent to trade LIVE"), Execution
Mode, the kill switch, and readiness.

It is ONE half of ``live_send_allowed()``:
    live_send_allowed() = is_live_execution_available() AND is_execution_armed()

Arming does NOT by itself send an order — every other gate (authorization, kill
switch, readiness, broker session, risk, reconciliation, execution mode == LIVE)
still applies. DEFAULTS TO DISARMED and fails closed.

Store: ``data/live_execution_arm.json``
{
  "armed": false,
  "armedBy": null, "armedAt": null,
  "disarmedBy": null, "disarmedAt": null,
  "reason": null
}
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_FIELDS = ("armed", "armedBy", "armedAt", "disarmedBy", "disarmedAt", "reason")

_DEFAULT: dict[str, Any] = {
    "armed": False,
    "armedBy": None,
    "armedAt": None,
    "disarmedBy": None,
    "disarmedAt": None,
    "reason": None,
}


def _store_path() -> Path:
    from app.config import DATA_DIR  # type: ignore
    base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[2] / "data"
    return base / "live_execution_arm.json"


def load_arm_state() -> dict[str, Any]:
    """Return the persisted arm record over the default shape. Fail-closed: missing,
    unreadable, or malformed store → ``armed`` coerced to False."""
    data = dict(_DEFAULT)
    try:
        raw = json.loads(_store_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k in _FIELDS:
                if k in raw:
                    data[k] = raw[k]
    except FileNotFoundError:
        return data
    except Exception as exc:
        logger.warning("LIVE_ARM_LOAD_FAILED | error=%s — defaulting to DISARMED",
                       type(exc).__name__)
        return dict(_DEFAULT)
    data["armed"] = data.get("armed") is True
    return data


def is_execution_armed() -> bool:
    """True ONLY when an operator has explicitly armed this host. Fail-closed."""
    try:
        return load_arm_state()["armed"] is True
    except Exception:
        return False


def set_arm_state(*, armed: Any, reason: Any, updated_by: Any) -> dict[str, Any]:
    """Validate then atomically persist the arm state with audit metadata. Raises
    ValueError on invalid input (fail-closed — nothing written). Writes ONLY the arm
    state; performs no broker call and touches no other gate."""
    if not isinstance(armed, bool):
        raise ValueError("INVALID_ARM:armed_must_be_boolean")
    op = str(updated_by).strip() if updated_by is not None else ""
    if not op:
        raise ValueError("INVALID_ARM:updatedBy_required")
    rsn = str(reason).strip() if reason is not None else ""
    if not rsn:
        raise ValueError("INVALID_ARM:reason_required")

    now = datetime.now(timezone.utc).isoformat()
    record = load_arm_state()
    record["armed"] = armed
    record["reason"] = rsn
    if armed:
        record["armedBy"] = op
        record["armedAt"] = now
    else:
        record["disarmedBy"] = op
        record["disarmedAt"] = now

    payload = {k: record.get(k) for k in _FIELDS}
    p = _store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(p)
    logger.warning("LIVE_ARM_SET | armed=%s | by=%s | reason=%s", armed, op, rsn)
    return payload
