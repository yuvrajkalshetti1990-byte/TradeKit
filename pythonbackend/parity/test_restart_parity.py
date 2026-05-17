"""
Restart Parity Test — verifies that RecursiveState survives a full JSON
round-trip (as done by the DB layer) without any drift.

Protocol
--------
1. Generate 375 synthetic straddle candles (one full trading day at 1-minute).
2. CONTINUOUS RUN:
       bootstrap_from_series(candles[:warmup])
       → update_indicators_incremental for bars warmup..374
       → capture final RecursiveState at bar 374
3. RESTART RUN:
       bootstrap_from_series(candles[:warmup])
       → update_indicators_incremental for bars warmup..RESTART_POINT-1
       → serialize RecursiveState via JSON (simulate DB persist)
       → deserialize RecursiveState via JSON (simulate DB restore)
       → continue update_indicators_incremental for bars RESTART_POINT..374
       → capture final RecursiveState at bar 374
4. Assert that every field in continuous_state == restart_state.

What this catches
-----------------
- Float precision loss in JSON serialization
- Missing fields silently defaulting to wrong values after deserialization
- vwma_buffer list-of-tuples round-trip (JSON stores as list-of-lists)
- bars_since_cross surviving None → omitted → default-None cycle
- vwap_pv_sum / vwap_v_sum cumulative sum drift
- st_upper / st_lower / st_val / st_dir supertrend band survival

Assertions
----------
Each RecursiveState field is compared with:
  - Exact equality for int/None fields
  - abs(delta) <= FLOAT_TOL for float fields
  - List/buffer fields compared element-by-element

Run
---
From pythonbackend/:
    python -m parity.test_restart_parity

Exit codes:
    0 — all assertions passed
    1 — one or more assertions failed
"""

from __future__ import annotations

import json
import math
import os
import random
import sys
from dataclasses import fields as dc_fields
from typing import Any

# Ensure pythonbackend/ is on sys.path
_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

from app.strategy.incremental_engine import update_indicators_incremental
from app.strategy.types import IndicatorSnapshot, RecursiveState
from app.strategy.constants import INDICATOR_LENGTH


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

TOTAL_BARS    = 375      # One full trading day at 1-minute bars
RESTART_POINT = 200      # Bar index at which to simulate the restart
FLOAT_TOL     = 1e-10   # Absolute tolerance for float field equality
RANDOM_SEED   = 42       # Reproducible synthetic data


# ---------------------------------------------------------------------------
# Synthetic candle generator
# ---------------------------------------------------------------------------

def _generate_candles(n: int, seed: int = RANDOM_SEED) -> list[dict]:
    """
    Generate n synthetic straddle candles with realistic random-walk prices
    and realistic intraday volume.  All candles use the same session date so
    VWAP is not reset mid-run.
    """
    rng = random.Random(seed)
    candles: list[dict] = []
    price = 22_000.0
    date  = "2025-01-15"

    for i in range(n):
        # Stochastic price walk
        move  = rng.gauss(0, 5.0)
        open_ = price
        close = max(price + move, 10.0)
        high  = max(open_, close) + abs(rng.gauss(0, 2.0))
        low   = min(open_, close) - abs(rng.gauss(0, 2.0))
        low   = max(low, 5.0)
        vol   = abs(rng.gauss(500, 200))

        # Simulate a second session starting at bar 200 (tests VWAP reset)
        session_date = "2025-01-16" if i >= RESTART_POINT else date

        candles.append({
            "timestamp":    f"{session_date}T{9 + i // 60:02d}:{i % 60:02d}:00+05:30",
            "date":         session_date,
            "open":         round(open_, 2),
            "high":         round(high, 2),
            "low":          round(low, 2),
            "close":        round(close, 2),
            "total_volume": round(vol, 2),
            "volume":       round(vol, 2),
        })
        price = close

    return candles


# ---------------------------------------------------------------------------
# JSON round-trip helper (simulates DB persist + restore)
# ---------------------------------------------------------------------------

def _json_roundtrip_state(snap: IndicatorSnapshot) -> IndicatorSnapshot:
    """
    Serialize the full IndicatorSnapshot (including RecursiveState) to JSON
    and deserialize it back, exactly as the DB layer does.
    """
    serialized   = json.dumps(snap.to_dict())
    deserialized = json.loads(serialized)
    return IndicatorSnapshot.from_dict(deserialized)


# ---------------------------------------------------------------------------
# Self-contained bootstrap — avoids the broken app.models.indicator_model
# transitive dependency that lives in bootstrap_from_series / indicators.py.
#
# The restart test's goal is: does RecursiveState survive a JSON round-trip?
# It does NOT test Pine parity (that is parity_diff.py's job).
# We therefore run from bar 0 with an empty IndicatorSnapshot and let the
# RMA / EMA naturally converge.  By bar 375 the state is well-established
# regardless of the cold-start seed.
# ---------------------------------------------------------------------------

def _bootstrap(candles: list[dict]) -> IndicatorSnapshot:
    """
    Run update_indicators_incremental from bar 0 with an empty initial state.
    No dependency on bootstrap_from_series or indicators.py.
    """
    snap = IndicatorSnapshot()
    for i in range(1, len(candles)):
        snap = update_indicators_incremental(
            prev=snap,
            current_candle=candles[i],
            prev_candle=candles[i - 1],
        )
    return snap


# ---------------------------------------------------------------------------
# Run helpers
# ---------------------------------------------------------------------------

def _run_continuous(candles: list[dict]) -> IndicatorSnapshot:
    """Run the engine continuously over all candles (no restart)."""
    return _bootstrap(candles)


def _run_with_restart(candles: list[dict], restart_at: int) -> IndicatorSnapshot:
    """Run the engine up to restart_at, do JSON round-trip, then continue."""
    # Phase 1: run up to restart point
    snap = IndicatorSnapshot()
    for i in range(1, restart_at):
        snap = update_indicators_incremental(
            prev=snap,
            current_candle=candles[i],
            prev_candle=candles[i - 1],
        )

    # Simulate DB persist + restore (JSON round-trip)
    snap = _json_roundtrip_state(snap)

    # Phase 2: continue from restart point
    for i in range(restart_at, len(candles)):
        snap = update_indicators_incremental(
            prev=snap,
            current_candle=candles[i],
            prev_candle=candles[i - 1],
        )
    return snap


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------

def _float_eq(a: Any, b: Any, tol: float = FLOAT_TOL) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    try:
        fa, fb = float(a), float(b)
        if math.isnan(fa) and math.isnan(fb):
            return True
        return abs(fa - fb) <= tol
    except (TypeError, ValueError):
        return False


def _assert_states_equal(
    cont: RecursiveState,
    rest: RecursiveState,
) -> list[str]:
    """
    Compare two RecursiveStates field by field.
    Returns list of failure messages; empty list = all good.
    """
    failures: list[str] = []

    # Compare all dataclass fields
    for f in dc_fields(RecursiveState):
        name  = f.name
        c_val = getattr(cont, name)
        r_val = getattr(rest, name)

        if name == "vwma_buffer":
            # List of (close, volume) tuples
            if len(c_val) != len(r_val):
                failures.append(
                    f"vwma_buffer length mismatch: "
                    f"continuous={len(c_val)} restart={len(r_val)}"
                )
                continue
            for j, (ce, re) in enumerate(zip(c_val, r_val)):
                if not (_float_eq(ce[0], re[0]) and _float_eq(ce[1], re[1])):
                    failures.append(
                        f"vwma_buffer[{j}] mismatch: "
                        f"continuous={ce} restart={re}"
                    )
            continue

        # Floats
        if isinstance(c_val, float) or isinstance(r_val, float):
            if not _float_eq(c_val, r_val):
                failures.append(
                    f"{name}: continuous={c_val!r} restart={r_val!r} "
                    f"delta={abs((c_val or 0.0) - (r_val or 0.0)):.2e}"
                )
            continue

        # int / None / str / bool
        if c_val != r_val:
            failures.append(
                f"{name}: continuous={c_val!r} restart={r_val!r}"
            )

    return failures


# ---------------------------------------------------------------------------
# Indicator snapshot comparison (top-level values: rsi, ema, etc.)
# ---------------------------------------------------------------------------

def _assert_snapshots_equal(
    cont: IndicatorSnapshot,
    rest: IndicatorSnapshot,
) -> list[str]:
    """Compare top-level indicator values (not recursive state)."""
    failures: list[str] = []
    numeric_fields = [
        ("rsi",   cont.rsi,   rest.rsi),
        ("roc",   cont.roc,   rest.roc),
        ("plus_di", cont.plus_di, rest.plus_di),
        ("minus_di", cont.minus_di, rest.minus_di),
        ("adx",   cont.adx,   rest.adx),
        ("ema",   cont.ema,   rest.ema),
        ("vwap",  cont.vwap,  rest.vwap),
        ("vwma",  cont.vwma,  rest.vwma),
        ("supertrend", cont.supertrend, rest.supertrend),
    ]
    for name, c_val, r_val in numeric_fields:
        if not _float_eq(c_val, r_val):
            failures.append(
                f"snapshot.{name}: continuous={c_val!r} restart={r_val!r}"
            )
    if cont.supertrend_direction != rest.supertrend_direction:
        failures.append(
            f"snapshot.supertrend_direction: "
            f"continuous={cont.supertrend_direction!r} restart={rest.supertrend_direction!r}"
        )
    return failures


# ---------------------------------------------------------------------------
# Main test runner
# ---------------------------------------------------------------------------

def run_restart_parity_test() -> int:
    print("=" * 64)
    print("RESTART PARITY TEST")
    print(f"  Total bars   : {TOTAL_BARS}")
    print(f"  Warmup bars  : {INDICATOR_LENGTH + 1}")
    print(f"  Restart at   : bar {RESTART_POINT}")
    print(f"  Float tol    : {FLOAT_TOL:.0e}")
    print("=" * 64)

    # --- Generate data ---
    print("\n[1/4] Generating synthetic candles…")
    candles = _generate_candles(TOTAL_BARS, RANDOM_SEED)
    print(f"      Generated {len(candles)} bars.")

    # --- Continuous run ---
    print("\n[2/4] Running continuous (no restart)…")
    cont_snap = _run_continuous(candles)
    print("      Done.")

    # --- Restart run ---
    print(f"\n[3/4] Running with JSON restart at bar {RESTART_POINT}…")
    rest_snap = _run_with_restart(candles, RESTART_POINT)
    print("      Done.")

    # --- Assertions ---
    print("\n[4/4] Comparing states…")
    failures: list[str] = []

    # Top-level indicator values
    failures += _assert_snapshots_equal(cont_snap, rest_snap)

    # Recursive state (all internal variables)
    failures += _assert_states_equal(
        cont_snap.recursive_state,
        rest_snap.recursive_state,
    )

    # --- Report ---
    print()
    if failures:
        print(f"❌ RESTART PARITY FAILED — {len(failures)} assertion(s):")
        for msg in failures:
            print(f"   • {msg}")
        return 1
    else:
        print("✅ RESTART PARITY PASSED — all fields survived JSON round-trip exactly.")
        print()
        # Print final state summary for audit trail
        rec = cont_snap.recursive_state
        print("Final RecursiveState (continuous run):")
        print(f"  rsi_avg_gain   = {rec.rsi_avg_gain}")
        print(f"  rsi_avg_loss   = {rec.rsi_avg_loss}")
        print(f"  adx_tr_rma     = {rec.adx_tr_rma}")
        print(f"  adx_plus_rma   = {rec.adx_plus_rma}")
        print(f"  adx_minus_rma  = {rec.adx_minus_rma}")
        print(f"  adx_rma        = {rec.adx_rma}")
        print(f"  atr_rma        = {rec.atr_rma}")
        print(f"  ema_val        = {rec.ema_val}")
        print(f"  st_upper       = {rec.st_upper}")
        print(f"  st_lower       = {rec.st_lower}")
        print(f"  st_dir         = {rec.st_dir}")
        print(f"  st_val         = {rec.st_val}")
        print(f"  vwap_pv_sum    = {rec.vwap_pv_sum}")
        print(f"  vwap_v_sum     = {rec.vwap_v_sum}")
        print(f"  vwap_session_date = {rec.vwap_session_date!r}")
        print(f"  vwma_buffer    = [{len(rec.vwma_buffer)} entries]")
        print(f"  bars_since_cross = {rec.bars_since_cross}")
        return 0


if __name__ == "__main__":
    sys.exit(run_restart_parity_test())
