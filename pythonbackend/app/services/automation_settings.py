"""Automation settings store — file-backed, IST-aware, PAPER-only.

Phase A of the Auto Start + Auto Strike workflow. This module owns ONLY the
persisted user preferences for the (future) scheduler. It does NOT start the
engine, fetch quotes, select strikes, or schedule anything — those land in
Phases B/C. Kept deliberately separate from the parity-sensitive
``strategy_config_<index>.json`` so engine/Pine parity is never touched.

HARD GUARANTEES:
  - No broker calls, no engine control, no LIVE enablement.
  - Stores only booleans / HH:mm strings / a source label / an index name.
  - Invalid times are rejected (ValueError); missing file → defaults.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from app.config import DATA_DIR

_SETTINGS_FILE = "automation_settings.json"
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")  # strict 24h HH:mm
_VALID_SOURCES = {"LIVE_QUOTE"}
_VALID_INDICES = {"NIFTY", "BANKNIFTY", "SENSEX"}

# Approved Phase A defaults. "9.1 AM IST" is 09:01 IST; auto-strike at 09:08 IST.
# AutoStartEngine is an ENGINE-LIFECYCLE setting (warmup), independent of execution
# routing (PAPER/LIVE). It controls only whether the engine auto-starts to warm market
# data / indicators / Day Open / signals — it does NOT decide PAPER vs LIVE routing.
DEFAULTS: dict[str, Any] = {
    "autoStartEngineEnabled": True,
    "autoStartEngineTimeIst": "09:01",
    "autoStrikeSelectionEnabled": True,
    "autoStrikeSelectionTimeIst": "09:08",
    "autoStrikeSelectionSource": "LIVE_QUOTE",
    "autoStrikeManualOverrideAllowed": True,
    "defaultIndex": "NIFTY",
}


def _path() -> Path:
    base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[2] / "data"
    return base / _SETTINGS_FILE


def is_valid_time(value: Any) -> bool:
    return isinstance(value, str) and bool(_TIME_RE.match(value))


# Backward-compat: the old PAPER-coupled key names are accepted as aliases of the new
# engine-lifecycle names, so existing persisted settings + clients keep working.
_KEY_ALIASES = {
    "autoStartPaperEngineEnabled": "autoStartEngineEnabled",
    "autoStartPaperEngineTimeIst": "autoStartEngineTimeIst",
}


def _apply_aliases(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return raw
    out = dict(raw)
    for old, new in _KEY_ALIASES.items():
        if old in out and new not in out:
            out[new] = out.pop(old)
    return out


def validate_settings(raw: dict[str, Any]) -> dict[str, Any]:
    """Coerce + validate against DEFAULTS. Unknown keys dropped. Raises
    ValueError on an invalid time / source / index. Booleans must be bools.
    Old key names (autoStartPaperEngine*) are accepted as aliases."""
    raw = _apply_aliases(raw)
    out = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        if key not in raw:
            continue
        val = raw[key]
        if key in ("autoStartEngineTimeIst", "autoStrikeSelectionTimeIst"):
            if not is_valid_time(val):
                raise ValueError(f"{key} must be HH:mm (24h IST), got {val!r}")
            out[key] = val
        elif key == "autoStrikeSelectionSource":
            if val not in _VALID_SOURCES:
                raise ValueError(f"{key} must be one of {sorted(_VALID_SOURCES)}, got {val!r}")
            out[key] = val
        elif key == "defaultIndex":
            up = str(val).upper()
            if up not in _VALID_INDICES:
                raise ValueError(f"{key} must be one of {sorted(_VALID_INDICES)}, got {val!r}")
            out[key] = up
        else:  # boolean flags
            if not isinstance(val, bool):
                raise ValueError(f"{key} must be a boolean, got {val!r}")
            out[key] = val
    return out


def load_settings() -> dict[str, Any]:
    """Return persisted settings merged over defaults. Missing/corrupt file →
    defaults (fail-safe; the file is a convenience, defaults are the source of
    truth). Any persisted invalid value falls back to its default."""
    p = _path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return dict(DEFAULTS)
    if not isinstance(raw, dict):
        return dict(DEFAULTS)
    try:
        return validate_settings(raw)
    except ValueError:
        # A hand-edited bad value should not crash reads — coerce per-field.
        merged = dict(DEFAULTS)
        for k, v in raw.items():
            if k not in DEFAULTS:
                continue
            try:
                merged.update(validate_settings({k: v}))
            except ValueError:
                pass  # keep default for that field
        return merged


def save_settings(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate then persist. Raises ValueError on invalid input (caller maps to
    HTTP 422). Returns the saved, normalized settings."""
    validated = validate_settings(raw)
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(validated, indent=2), encoding="utf-8")
    return validated
