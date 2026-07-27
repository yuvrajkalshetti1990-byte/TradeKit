"""AI Market Intelligence Engine settings store — file-backed (PR-2 / M0).

Persisted, validated configuration for the advisory-only AI engine. This
module owns ONLY user preferences. It does NOT start jobs, call the LLM,
fetch market data, or touch any trading path — those are ai_intel/* (PR-3+).

HARD GUARANTEES:
  - No broker calls, no engine control, no LIVE enablement.
  - masterEnabled defaults to False on a fresh deploy (deployment-safety
    override of design §8.1-B's ON default — execution plan §1.1/§10: the
    engine ships fully dark and the operator flips it on after verification).
  - Invalid values are rejected (ValueError); missing file -> defaults.

Baseline: docs/AI_MARKET_INTELLIGENCE_ENGINE_DESIGN.md v1.2 §8.1-B.
Mirrors the app/services/automation_settings.py pattern (load/validate/save).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.config import DATA_DIR

_SETTINGS_FILE = "ai_settings.json"

_VALID_ATM_WINDOW_MODES = {"STATIC", "ADAPTIVE_EM"}
_VALID_PHASE2_BASELINE_TIMES = {"09:18", "09:21"}
_VALID_MODEL_TIERS = {"ECONOMY", "BALANCED"}
_VALID_INDICES = {"NIFTY", "BANKNIFTY", "SENSEX"}

# design §11-R12: "Hard caps (re-runs <= 3/day)" — the settings value is
# user-configurable within this system-wide ceiling, never above it.
_MAX_PHASE2_RERUNS_CEILING = 3

# design §8.1-B, verbatim defaults — EXCEPT masterEnabled (see module docstring
# and execution-plan §1.1/§10 for the deployment-safety override).
DEFAULTS: dict[str, Any] = {
    "masterEnabled": False,
    "phase1Enabled": True,
    "phase2Enabled": True,
    "storeHistoryEnabled": True,
    "retentionDays": 180,
    "compareVsActualEnabled": True,
    "compareVsExecutedEnabled": True,
    "atmWindowMode": "STATIC",
    "windowK": 1.5,
    "windowMin": 8,
    "windowMax": 25,
    "phase2BaselineTime": "09:18",
    "phase2EventRerunsEnabled": True,
    "phase2MaxRerunsPerDay": 3,
    "timelineRescoresEnabled": True,
    "modelTier": "BALANCED",
    "indices": ["NIFTY"],
    "confidenceDisplayFloor": 0.0,
    # Provider is configuration, not code (design §12.1: "Model strings are
    # config, never code"). ANTHROPIC stays the default so an existing
    # deployment's behaviour is unchanged by upgrading.
    "llmProvider": "ANTHROPIC",
    # None -> use the selected provider's per-phase default (see
    # app/ai_intel/llm/providers.DEFAULT_MODELS), honouring modelTier.
    "llmModelPhase1": None,
    "llmModelPhase2": None,
}

_BOOL_KEYS = (
    "masterEnabled", "phase1Enabled", "phase2Enabled", "storeHistoryEnabled",
    "compareVsActualEnabled", "compareVsExecutedEnabled",
    "phase2EventRerunsEnabled", "timelineRescoresEnabled",
)


def _path() -> Path:
    base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[2] / "data"
    return base / _SETTINGS_FILE


def _validate_one(key: str, val: Any) -> Any:
    """Validate+coerce a single key. Raises ValueError on an invalid value."""
    if key in _BOOL_KEYS:
        if not isinstance(val, bool):
            raise ValueError(f"{key} must be a boolean, got {val!r}")
        return val

    if key == "retentionDays":
        if not isinstance(val, int) or isinstance(val, bool) or not (1 <= val <= 3650):
            raise ValueError(f"{key} must be an int in [1, 3650], got {val!r}")
        return val

    if key == "atmWindowMode":
        up = str(val).upper()
        if up not in _VALID_ATM_WINDOW_MODES:
            raise ValueError(
                f"{key} must be one of {sorted(_VALID_ATM_WINDOW_MODES)}, got {val!r}"
            )
        return up

    if key == "windowK":
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not (0 < val <= 10):
            raise ValueError(f"{key} must be a number in (0, 10], got {val!r}")
        return float(val)

    if key in ("windowMin", "windowMax"):
        if not isinstance(val, int) or isinstance(val, bool) or not (1 <= val <= 100):
            raise ValueError(f"{key} must be an int in [1, 100], got {val!r}")
        return val

    if key == "phase2BaselineTime":
        if val not in _VALID_PHASE2_BASELINE_TIMES:
            raise ValueError(
                f"{key} must be one of {sorted(_VALID_PHASE2_BASELINE_TIMES)}, got {val!r}"
            )
        return val

    if key == "phase2MaxRerunsPerDay":
        if (not isinstance(val, int) or isinstance(val, bool)
                or not (1 <= val <= _MAX_PHASE2_RERUNS_CEILING)):
            raise ValueError(
                f"{key} must be an int in [1, {_MAX_PHASE2_RERUNS_CEILING}] "
                f"(design R12 hard cap), got {val!r}"
            )
        return val

    if key == "modelTier":
        up = str(val).upper()
        if up not in _VALID_MODEL_TIERS:
            raise ValueError(f"{key} must be one of {sorted(_VALID_MODEL_TIERS)}, got {val!r}")
        return up

    if key == "indices":
        if not isinstance(val, list) or not val:
            raise ValueError(f"{key} must be a non-empty list, got {val!r}")
        up = [str(v).upper() for v in val]
        bad = [v for v in up if v not in _VALID_INDICES]
        if bad:
            raise ValueError(
                f"{key} contains unknown index/indices {bad}; "
                f"must be from {sorted(_VALID_INDICES)}"
            )
        # de-dupe, preserve order
        seen: list[str] = []
        for v in up:
            if v not in seen:
                seen.append(v)
        return seen

    if key == "llmProvider":
        from app.ai_intel.llm.providers import SUPPORTED_PROVIDERS
        up = str(val).upper()
        if up not in SUPPORTED_PROVIDERS:
            raise ValueError(
                f"{key} must be one of {sorted(SUPPORTED_PROVIDERS)}, got {val!r}"
            )
        return up

    if key in ("llmModelPhase1", "llmModelPhase2"):
        # None/"" = "use the provider's default for this phase". Any other
        # value is passed to the provider verbatim — deliberately NOT
        # validated against an allowlist: model names change faster than this
        # codebase ships, and an unknown name fails loudly at call time
        # (degrading to rules-only) rather than being silently rejected here.
        if val is None or val == "":
            return None
        if not isinstance(val, str):
            raise ValueError(f"{key} must be a string or null, got {val!r}")
        return val

    if key == "confidenceDisplayFloor":
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not (0 <= val <= 1):
            raise ValueError(f"{key} must be a number in [0, 1], got {val!r}")
        return float(val)

    raise AssertionError(f"unhandled settings key: {key}")  # pragma: no cover


def validate_settings(raw: dict[str, Any]) -> dict[str, Any]:
    """Coerce + validate against DEFAULTS. Unknown keys dropped. Raises
    ValueError on any invalid value. Cross-field: windowMin must not exceed
    windowMax (design §4.5's clamp(..., min, max) is meaningless otherwise)."""
    out = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        if key not in raw:
            continue
        out[key] = _validate_one(key, raw[key])

    if out["windowMin"] > out["windowMax"]:
        raise ValueError(
            f"windowMin ({out['windowMin']}) must be <= windowMax ({out['windowMax']})"
        )
    return out


def load_settings() -> dict[str, Any]:
    """Return persisted settings merged over defaults. Missing/corrupt file ->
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
                merged.update(validate_settings({**merged, k: v}))
            except ValueError:
                pass  # keep default (or last-good value) for that field
        return merged


def save_settings(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate then persist. Raises ValueError on invalid input (caller maps
    to HTTP 422). Returns the saved, normalized settings. Cross-field
    validation (windowMin <= windowMax) runs against a merge of the current
    persisted settings + this partial update, matching PUT's partial-update
    semantics."""
    current = load_settings()
    merged = {**current, **raw}
    validated = validate_settings(merged)
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(validated, indent=2), encoding="utf-8")
    return validated
