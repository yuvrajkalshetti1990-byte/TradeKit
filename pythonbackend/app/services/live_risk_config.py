"""LIVE risk-limit configuration — SINGLE persisted authority (LIVE-10B).

Source of truth: a persisted JSON store (``data/live_risk_config.json``). This is the
ONE authority that the runtime risk gate (LIVE-9A), readiness, and the Risk UI all
read/write — no second source. Environment variables remain ONLY as a one-way
bootstrap fallback for when the store has never been written (so existing ops/tests
keep working); once the store exists it is authoritative.

  dailyMtmLimit       (positive number)   — daily MTM loss limit (₹)
  dailyLossLimit      (positive number)   — daily realized loss limit (₹)
  maxLotsPerOrder     (integer >= 1)      — safety CEILING (not the execution lot
                                            source; strategy lot dropdown owns that)
  maxOpenLiveOrders   (integer >= 1)

Per-field status is tri-state: True (configured + valid), False (present but INVALID
— blocks), None (missing — blocks). Setting values does NOT enable LIVE. No secrets.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Bootstrap env var names (fallback only — see module docstring).
_ENV = {
    "dailyMtmLimit": "LIVE_DAILY_MTM_LIMIT",
    "dailyLossLimit": "LIVE_DAILY_LOSS_LIMIT",
    "maxLotsPerOrder": "LIVE_MAX_LOTS_PER_ORDER",
    "maxOpenLiveOrders": "LIVE_MAX_OPEN_LIVE_ORDERS",
}
_FIELDS = tuple(_ENV.keys())


def _store_path() -> Path:
    from app.config import DATA_DIR  # type: ignore
    base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[2] / "data"
    return base / "live_risk_config.json"


# ── persisted store (the authority) ──────────────────────────────────────────
def load_risk_config_store() -> dict[str, Any] | None:
    """Read the persisted store, or None if it has never been written."""
    try:
        return json.loads(_store_path().read_text(encoding="utf-8"))
    except Exception:
        return None


def _vnum(v: Any) -> tuple[float | None, bool | None]:
    if v is None or (isinstance(v, str) and v.strip() == ""):
        return None, None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None, False
    return (f, True) if f > 0 else (f, False)


def _vint(v: Any, minimum: int) -> tuple[int | None, bool | None]:
    if v is None or (isinstance(v, str) and v.strip() == ""):
        return None, None
    try:
        i = int(float(v))
    except (TypeError, ValueError):
        return None, False
    return (i, True) if i >= minimum else (i, False)


def validate_risk_values(values: dict[str, Any]) -> dict[str, Any]:
    """Validate a raw {field: value} dict (numbers or numeric strings). Returns
    {valid, errors:{field:reason}, normalized:{field:number|None}}. Fail-closed:
    any missing/invalid field → valid=False."""
    mtm_v, mtm_ok = _vnum(values.get("dailyMtmLimit"))
    loss_v, loss_ok = _vnum(values.get("dailyLossLimit"))
    lots_v, lots_ok = _vint(values.get("maxLotsPerOrder"), 1)
    open_v, open_ok = _vint(values.get("maxOpenLiveOrders"), 1)
    status = {"dailyMtmLimit": mtm_ok, "dailyLossLimit": loss_ok,
              "maxLotsPerOrder": lots_ok, "maxOpenLiveOrders": open_ok}
    errors = {k: ("MISSING" if s is None else "INVALID")
              for k, s in status.items() if s is not True}
    return {"valid": not errors, "errors": errors,
            "normalized": {"dailyMtmLimit": mtm_v, "dailyLossLimit": loss_v,
                           "maxLotsPerOrder": lots_v, "maxOpenLiveOrders": open_v}}


def save_risk_config_store(values: dict[str, Any], *, updated_by: str = "UI") -> dict[str, Any]:
    """Validate then atomically persist the risk config (the single authority).
    Stamps an audit timestamp. Raises ValueError on invalid input (fail-closed —
    nothing is written). Returns the stored payload."""
    v = validate_risk_values(values)
    if not v["valid"]:
        raise ValueError(f"INVALID_RISK_CONFIG:{v['errors']}")
    payload = {"values": v["normalized"], "updatedAt": datetime.now(timezone.utc).isoformat(),
               "updatedBy": updated_by}
    p = _store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(p)  # atomic
    return payload


def _raw_values() -> tuple[dict[str, Any], str, str | None]:
    """Return (raw values, source, updatedAt). Store is authoritative; env is a
    bootstrap fallback only when the store is absent."""
    store = load_risk_config_store()
    if store and isinstance(store.get("values"), dict):
        return store["values"], "store", store.get("updatedAt")
    return {k: os.getenv(env) for k, env in _ENV.items()}, "env", None


def get_risk_config() -> dict[str, Any]:
    """The single risk authority for runtime gate + readiness + UI. Returns per-field
    tri-state status + overall + exposed values + source + audit timestamp."""
    raw, source, updated_at = _raw_values()
    mtm_v, mtm_ok = _vnum(raw.get("dailyMtmLimit"))
    loss_v, loss_ok = _vnum(raw.get("dailyLossLimit"))
    lots_v, lots_ok = _vint(raw.get("maxLotsPerOrder"), 1)
    open_v, open_ok = _vint(raw.get("maxOpenLiveOrders"), 1)
    overall = all(s is True for s in (mtm_ok, loss_ok, lots_ok, open_ok))
    return {
        "dailyMtmLimitConfigured": mtm_ok,
        "dailyLossLimitConfigured": loss_ok,
        "maxLotsPerOrderConfigured": lots_ok,
        "maxOpenLiveOrdersConfigured": open_ok,
        "riskLimitsConfigured": True if overall else (
            False if any(s is False for s in (mtm_ok, loss_ok, lots_ok, open_ok)) else None),
        "values": {"dailyMtmLimit": mtm_v, "dailyLossLimit": loss_v,
                   "maxLotsPerOrder": lots_v, "maxOpenLiveOrders": open_v},
        "source": source,
        "updatedAt": updated_at,
    }
