"""LIVE-11B — Operator-controlled LIVE capability (single persisted authority).

A persistent operator switch that records whether LIVE execution capability has
been explicitly enabled by an authorized operator. It DEFAULTS TO DISABLED and
fails closed.

What enabling this does NOT do (hard guarantee):
  - it does NOT disengage the kill switch,
  - it does NOT change execution mode (PAPER stays PAPER),
  - it does NOT log into the broker or call any broker mutation,
  - it does NOT modify strategy / risk / reconciliation / order-builder logic,
  - it does NOT bypass operational readiness.

It ONLY records operator capability state. The live submit boundary
(``submit_live_order`` / ``cancel_live_order``) checks this as ONE MORE necessary
gate placed right after the kill switch — every other backstop
(``LIVE_SEND_CAPABILITY_IMPLEMENTED``, the live-env gate, readiness, runtime risk,
reconciliation, rate-limit, duplicate guard, the disabled send adapter) remains in
force. Capability alone therefore can never permit a broker mutation.

Store: ``data/live_capability.json``
{
  "enabled": false,
  "enabledBy": null, "enabledAt": null,
  "disabledBy": null, "disabledAt": null,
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

_FIELDS = ("enabled", "enabledBy", "enabledAt", "disabledBy", "disabledAt", "reason")

# Fail-safe default: capability disabled, no audit metadata.
_DEFAULT: dict[str, Any] = {
    "enabled": False,
    "enabledBy": None,
    "enabledAt": None,
    "disabledBy": None,
    "disabledAt": None,
    "reason": None,
}


def _store_path() -> Path:
    from app.config import DATA_DIR  # type: ignore
    base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[2] / "data"
    return base / "live_capability.json"


def load_capability() -> dict[str, Any]:
    """Return the persisted capability record, normalized over the default shape.
    Fail-closed: if the file is missing, unreadable, or malformed, ``enabled`` is
    coerced to False. ``enabled`` is always a real bool (never a truthy string)."""
    data = dict(_DEFAULT)
    try:
        raw = json.loads(_store_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k in _FIELDS:
                if k in raw:
                    data[k] = raw[k]
    except FileNotFoundError:
        return data
    except Exception as exc:  # malformed store → fail closed
        logger.warning("LIVE_CAPABILITY_LOAD_FAILED | error=%s — defaulting to DISABLED",
                       type(exc).__name__)
        return dict(_DEFAULT)
    # Fail-closed coercion: only a real boolean True means enabled.
    data["enabled"] = data.get("enabled") is True
    return data


def is_capability_enabled() -> bool:
    """True ONLY when an operator has explicitly enabled capability. Fail-closed."""
    return load_capability()["enabled"] is True


def set_capability(*, enabled: Any, reason: Any, updated_by: Any) -> dict[str, Any]:
    """Validate then atomically persist the operator capability state. Stamps audit
    metadata (who/when) for the transition. Raises ValueError on invalid input —
    fail-closed: nothing is written. Returns the stored record.

    This ONLY writes capability state. It performs no broker call and does not touch
    the kill switch, execution mode, readiness, risk, reconciliation, or strategy."""
    if not isinstance(enabled, bool):
        raise ValueError("INVALID_CAPABILITY:enabled_must_be_boolean")
    op = str(updated_by).strip() if updated_by is not None else ""
    if not op:
        raise ValueError("INVALID_CAPABILITY:updatedBy_required")
    rsn = str(reason).strip() if reason is not None else ""
    if not rsn:
        raise ValueError("INVALID_CAPABILITY:reason_required")

    now = datetime.now(timezone.utc).isoformat()
    record = load_capability()  # preserve the opposite transition's audit metadata
    record["enabled"] = enabled
    record["reason"] = rsn
    if enabled:
        record["enabledBy"] = op
        record["enabledAt"] = now
    else:
        record["disabledBy"] = op
        record["disabledAt"] = now

    payload = {k: record.get(k) for k in _FIELDS}  # ordered, shape-locked
    p = _store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(p)  # atomic
    logger.warning("LIVE_CAPABILITY_SET | enabled=%s | by=%s | reason=%s",
                   enabled, op, rsn)
    return payload
