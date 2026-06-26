"""Characterization test harness — Task 1.

Provides:
  - load_scenario(name)       → dict  (loads a golden scenario JSON)
  - _round_floats(obj)        → obj   (recursively round floats for determinism)
  - canonical_json(obj)       → str   (sorted-keys, float-rounded, deterministic JSON)
  - assert_or_capture(name, obj) → None  (snapshot assert-or-write helper)

The runner_for_scenario fixture is in conftest.py.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Ensure pythonbackend/ is on sys.path so backend imports work in tests.
# ---------------------------------------------------------------------------
_HARNESS_DIR = Path(__file__).resolve().parent          # tests/characterization/
_BACKEND_DIR = _HARNESS_DIR.parent.parent               # pythonbackend/
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SCENARIOS_DIR = _BACKEND_DIR / "data" / "golden_scenarios"
SNAPSHOTS_DIR = _HARNESS_DIR / "snapshots"

# ---------------------------------------------------------------------------
# Float rounding — 6 decimal places is enough to suppress 1e-7 noise while
# keeping meaningful precision for price/indicator values.
# ---------------------------------------------------------------------------
_FLOAT_PRECISION = 6


def _round_floats(obj: Any) -> Any:
    """Recursively round all floats in obj to _FLOAT_PRECISION decimal places."""
    if isinstance(obj, float):
        return round(obj, _FLOAT_PRECISION)
    if isinstance(obj, dict):
        return {k: _round_floats(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_round_floats(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(_round_floats(v) for v in obj)
    return obj


def canonical_json(obj: Any) -> str:
    """Return a deterministic JSON string: sorted keys, floats rounded.

    Key order and tiny float noise (1e-7 level) do not cause spurious diffs.
    """
    rounded = _round_floats(obj)
    return json.dumps(rounded, sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# Volatile live-market fields.
#
# These are populated from live Fyers quote calls / day-open seeding that are
# gated by market hours, token presence, and DB/engine state
# (strategy_routes.get_table_snapshot, app/services/trade_dto.build_strike_row_*).
# Their value is present (float/str) when data exists and None otherwise — so the
# same endpoint yields e.g. niftySpot=float / dayOpenSource=str during a tokened
# market session and niftySpot=None / dayOpenSource=None in a tokenless CI run.
# Contract tests pin SHAPE, not live values, so we coerce these specific fields
# to a single stable type before shaping. This makes NoneType <-> value on market
# data a non-event for contract drift while still catching a field being
# added/removed/renamed (coercion is by key name, not by value).
#
# Two groups by natural type so the coerced shape matches the stored snapshot
# (no snapshot rewrite required):
#   - FLOAT fields  -> 0.0  (shape "float")
#   - STR   fields  -> ""   (shape "str")
# ---------------------------------------------------------------------------
VOLATILE_MARKET_FLOAT_FIELDS = frozenset({
    "niftySpot", "bankNiftySpot", "vixPrice",
    "niftyChangePercent", "bankNiftyChangePercent", "vixChangePercent",
    # per-strike value fields: float once a quote / day-open exists, None before
    "open", "change",
})

# per-strike day-open provenance: a string once a day_open is seeded
# (e.g. "LIVE_TICK_0915_PROVISIONAL") and None before any seed.
VOLATILE_MARKET_STR_FIELDS = frozenset({
    "dayOpenSource", "dayOpenTimestamp",
})

# Combined set (back-compat for any external reference to the original name).
VOLATILE_MARKET_FIELDS = VOLATILE_MARKET_FLOAT_FIELDS | VOLATILE_MARKET_STR_FIELDS


def canonicalize_volatile(obj: Any) -> Any:
    """Recursively replace volatile market fields with a fixed-type sentinel.

    Only the values of volatile keys are normalized — float fields to 0.0, str
    fields to "" — every other key/value and the overall structure is untouched,
    so field add/remove/rename still drifts the contract.
    """
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k in VOLATILE_MARKET_FLOAT_FIELDS:
                out[k] = 0.0
            elif k in VOLATILE_MARKET_STR_FIELDS:
                out[k] = ""
            else:
                out[k] = canonicalize_volatile(v)
        return out
    if isinstance(obj, list):
        return [canonicalize_volatile(v) for v in obj]
    return obj


# ---------------------------------------------------------------------------
# Golden scenario loader
# ---------------------------------------------------------------------------
def load_scenario(name: str) -> dict:
    """Load and return a golden scenario by name.

    Expects a file at: pythonbackend/data/golden_scenarios/<name>.json
    Shape: {name, index, date, strikes: {S3: [candle, ...]}}
    """
    path = SCENARIOS_DIR / f"{name}.json"
    if not path.exists():
        raise FileNotFoundError(
            f"Golden scenario '{name}' not found at {path}. "
            f"Available: {[p.stem for p in SCENARIOS_DIR.glob('*.json')]}"
        )
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data


# ---------------------------------------------------------------------------
# Snapshot assert-or-capture
# ---------------------------------------------------------------------------
def assert_or_capture(name: str, obj: Any) -> None:
    """Assert that obj matches the stored snapshot for name, or capture it.

    If the snapshot does not exist, writes it (capture mode) — test PASSES.
    If the snapshot exists, compares canonical_json(obj) to the stored value.
    On mismatch, raises AssertionError with a diff hint.

    Snapshot files live in: tests/characterization/snapshots/<name>.json
    To reset a snapshot, delete its file and re-run the test.
    """
    SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    snap_path = SNAPSHOTS_DIR / f"{name}.json"
    current = canonical_json(obj)

    if not snap_path.exists():
        snap_path.write_text(current, encoding="utf-8")
        return  # captured — test passes

    stored = snap_path.read_text(encoding="utf-8").strip()
    assert current == stored, (
        f"Snapshot mismatch for '{name}'.\n"
        f"  Stored:  {stored[:200]}{'...' if len(stored) > 200 else ''}\n"
        f"  Current: {current[:200]}{'...' if len(current) > 200 else ''}\n"
        f"  To reset: delete {snap_path}"
    )
