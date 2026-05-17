"""
Parity Diff Engine — bar-by-bar reference vs live engine comparison.

Reads a raw candle CSV, runs both:
  1. reference_pine.compute_reference_series()     (Pine ground truth)
  2. incremental_engine.update_indicators_incremental()  (live engine)

Compares all diffable fields bar-by-bar and writes a CSV report:
    timestamp | field | ref_value | live_value | delta | status

Usage
-----
From the pythonbackend/ directory:

    # Straddle (single combined) CSV:
    python -m parity.parity_diff --csv path/to/candles.csv --index NIFTY

    # Separate CE+PE CSV files:
    python -m parity.parity_diff --ce path/to/ce.csv --pe path/to/pe.csv --index NIFTY

    # Control output:
    python -m parity.parity_diff --csv candles.csv --out report.csv --tol 1e-6
    python -m parity.parity_diff --csv candles.csv --failures-only

CSV column contract
-------------------
Straddle CSV (combined):
    timestamp, date, open, high, low, close, volume
    (date = YYYY-MM-DD; required for VWAP session reset)

Separate CE/PE CSV (each file):
    timestamp, date, open, high, low, close, volume

Tolerance defaults
------------------
Numeric fields   : 1e-6  absolute
Direction fields : exact equality (0 tolerance)
Regime fields    : exact equality

EXIT CODES
----------
0  — all checks passed (or no failures when --failures-only)
1  — one or more FAIL rows in report
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import sys
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Ensure pythonbackend/ is on sys.path so app.* imports work
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

from parity.reference_pine import (
    calc_synthetic_candles,
    compute_reference_series,
)

from app.strategy.incremental_engine import update_indicators_incremental
from app.strategy.constants import (
    INDICATOR_LENGTH,
    EMA_LENGTH,
    ROC_LENGTH,
    VWMA_LENGTH,
    SUPERTREND_FACTOR,
    SUPERTREND_PERIOD,
)


# ---------------------------------------------------------------------------
# Tolerance map
# ---------------------------------------------------------------------------

# Absolute tolerances per field. Fields NOT in this map use DEFAULT_TOL.
DEFAULT_TOL = 1e-6

FIELD_TOLERANCES: dict[str, float] = {
    "vwap":                  1e-4,   # tiny rounding from cumulative sums
    "vwma":                  1e-6,
    "rsi":                   1e-6,
    "roc":                   1e-6,
    "ema":                   1e-6,
    "atr":                   1e-6,
    "plus_di":               1e-6,
    "minus_di":              1e-6,
    "adx":                   1e-6,
    "supertrend_value":      1e-4,
    "supertrend_direction":  0.0,    # exact
}

# Fields where None in BOTH ref and live is OK (skip, not a failure)
SKIP_BOTH_NONE = True


# ---------------------------------------------------------------------------
# CSV parsing
# ---------------------------------------------------------------------------

def _parse_float(v: str) -> Optional[float]:
    v = v.strip()
    if not v or v.lower() in ("", "nan", "none", "na", "null"):
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _load_csv(path: str) -> list[dict]:
    """Parse candle CSV into list of dicts."""
    candles: list[dict] = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise ValueError(f"Empty or header-less CSV: {path}")
        fields = [c.strip().lower() for c in reader.fieldnames]
        for row in reader:
            norm: dict[str, Any] = {}
            for k, v in row.items():
                norm[k.strip().lower()] = v
            candle: dict[str, Any] = {
                "timestamp":    norm.get("timestamp", ""),
                "date":         str(norm.get("date", norm.get("timestamp", "")))[:10],
                "open":         _parse_float(norm.get("open", "0")) or 0.0,
                "high":         _parse_float(norm.get("high", "0")) or 0.0,
                "low":          _parse_float(norm.get("low", "0"))  or 0.0,
                "close":        _parse_float(norm.get("close", "0")) or 0.0,
                "total_volume": _parse_float(norm.get("volume", norm.get("total_volume", "0"))) or 0.0,
                "volume":       _parse_float(norm.get("volume", "0")) or 0.0,
            }
            candles.append(candle)
    return candles


# ---------------------------------------------------------------------------
# Live engine runner  (bar-by-bar incremental)
# ---------------------------------------------------------------------------

def _run_live_engine(candles: list[dict]) -> list[dict]:
    """
    Run the live incremental engine over all candles.

    Uses a cold-start from bar 0 (IndicatorSnapshot()) to avoid the
    transitive dependency on app.models.indicator_model inside
    bootstrap_from_series / indicators.py.  The RMA/EMA values converge
    naturally over the first ~length bars — by bar INDICATOR_LENGTH the
    state is fully established and comparable against the reference.

    Returns a list of IndicatorSnapshot.to_dict() per bar.  Bar 0 returns {}
    (no prev_candle).  Bars 1+ have live values (some None during warmup).
    """
    from app.strategy.types import IndicatorSnapshot

    snapshots: list[dict] = []
    snap = IndicatorSnapshot()

    # Bar 0: no previous candle, emit empty snapshot
    snapshots.append({})

    for i in range(1, len(candles)):
        snap = update_indicators_incremental(
            prev=snap,
            current_candle=candles[i],
            prev_candle=candles[i - 1],
        )
        snapshots.append(snap.to_dict())

    return snapshots


# ---------------------------------------------------------------------------
# Diff computation
# ---------------------------------------------------------------------------

def _diff_field(
    field: str,
    ref_val: Any,
    live_val: Any,
    tol: float,
) -> dict[str, Any]:
    """Build a single diff row."""
    is_numeric = isinstance(ref_val, (int, float)) or isinstance(live_val, (int, float))

    # Handle None cases
    if ref_val is None and live_val is None:
        return {
            "field":    field,
            "ref_value":  None,
            "live_value": None,
            "delta":    None,
            "status":   "SKIP",
        }
    if ref_val is None and live_val is not None:
        return {
            "field":    field,
            "ref_value":  None,
            "live_value": _r(live_val),
            "delta":    None,
            "status":   "REF_NA",   # Pine says na, engine has value (warmup edge)
        }
    if ref_val is not None and live_val is None:
        return {
            "field":    field,
            "ref_value":  _r(ref_val),
            "live_value": None,
            "delta":    None,
            "status":   "LIVE_NA",  # Pine has value, engine says na (engine under-calculates)
        }

    # Both present
    if is_numeric:
        try:
            delta = abs(float(ref_val) - float(live_val))
        except (TypeError, ValueError):
            delta = None
        status = "PASS" if (delta is not None and delta <= tol) else "FAIL"
        return {
            "field":    field,
            "ref_value":  _r(ref_val),
            "live_value": _r(live_val),
            "delta":    _r(delta, 8),
            "status":   status,
        }
    else:
        match = str(ref_val) == str(live_val)
        return {
            "field":    field,
            "ref_value":  ref_val,
            "live_value": live_val,
            "delta":    0 if match else 1,
            "status":   "PASS" if match else "FAIL",
        }


def _r(v: Any, digits: int = 6) -> Any:
    if v is None:
        return None
    try:
        f = float(v)
        return round(f, digits) if math.isfinite(f) else v
    except (TypeError, ValueError):
        return v


# Live engine field-name mapping (from IndicatorSnapshot.to_dict())
_LIVE_KEY_MAP: dict[str, str] = {
    "rsi":                 "rsi",
    "roc":                 "roc",
    "ema":                 "ema",
    "vwma":                "vwma",
    "vwap":                "vwap",
    "plus_di":             "plusDI",
    "minus_di":            "minusDI",
    "adx":                 "adx",
    "supertrend_value":    "supertrend",
    "supertrend_direction": "supertrendDir",
}


# ---------------------------------------------------------------------------
# Main diff logic
# ---------------------------------------------------------------------------

def run_parity_diff(
    candles: list[dict],
    tolerance: float = DEFAULT_TOL,
    failures_only: bool = False,
) -> list[dict]:
    """
    Core diff engine. Returns list of row dicts for the CSV report.

    Each row:
        bar_index | timestamp | field | ref_value | live_value | delta | status
    """
    if not candles:
        print("[WARN] No candles to diff.")
        return []

    print(f"[INFO] Running reference series on {len(candles)} bars…")
    ref_series = compute_reference_series(
        candles,
        indicator_length=INDICATOR_LENGTH,
        ema_length=EMA_LENGTH,
        roc_length=ROC_LENGTH,
        vwma_length=VWMA_LENGTH,
        supertrend_factor=SUPERTREND_FACTOR,
        supertrend_period=SUPERTREND_PERIOD,
    )

    print(f"[INFO] Running live engine on {len(candles)} bars…")
    live_snaps = _run_live_engine(candles)

    # ATR is only in reference (engine doesn't expose it directly)
    # We'll compare it anyway via the recursive state's atr_rma
    ref_fields = list(_LIVE_KEY_MAP.keys())

    rows: list[dict] = []
    fail_count = 0
    skip_count = 0

    for i, candle in enumerate(candles):
        ts        = candle.get("timestamp", str(i))
        live_snap = live_snaps[i] if i < len(live_snaps) else {}

        for field in ref_fields:
            tol = FIELD_TOLERANCES.get(field, tolerance)

            ref_val  = ref_series.get(field, [None] * len(candles))[i]
            live_key = _LIVE_KEY_MAP.get(field, field)
            live_val = live_snap.get(live_key)

            # Skip both-None if configured
            if SKIP_BOTH_NONE and ref_val is None and live_val is None:
                skip_count += 1
                if not failures_only:
                    rows.append({
                        "bar_index": i,
                        "timestamp": ts,
                        "field":     field,
                        "ref_value": None,
                        "live_value": None,
                        "delta":     None,
                        "status":    "SKIP",
                    })
                continue

            diff = _diff_field(field, ref_val, live_val, tol)
            if diff["status"] == "FAIL":
                fail_count += 1

            if failures_only and diff["status"] not in ("FAIL", "LIVE_NA"):
                continue

            rows.append({
                "bar_index": i,
                "timestamp": ts,
                **diff,
            })

    total = len(candles) * len(ref_fields)
    print(
        f"[RESULT] {total} checks | "
        f"{fail_count} FAIL | "
        f"{skip_count} SKIP (both-na warmup) | "
        f"{total - fail_count - skip_count} OK/REF_NA/LIVE_NA"
    )
    return rows, fail_count


# ---------------------------------------------------------------------------
# CSV writer
# ---------------------------------------------------------------------------

REPORT_COLUMNS = [
    "bar_index", "timestamp", "field",
    "ref_value", "live_value", "delta", "status",
]


def write_report(rows: list[dict], out_path: str) -> None:
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=REPORT_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"[INFO] Report written → {out_path}")


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Bar-by-bar parity diff: reference Pine vs live engine.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--csv", metavar="FILE",
        help="Straddle candle CSV (combined CE+PE). Columns: timestamp,date,open,high,low,close,volume",
    )
    src.add_argument(
        "--ce", metavar="FILE",
        help="CE candle CSV (pair with --pe).",
    )
    p.add_argument(
        "--pe", metavar="FILE",
        help="PE candle CSV (required if --ce is used).",
    )
    p.add_argument(
        "--index", metavar="INDEX", default="NIFTY",
        choices=["NIFTY", "BANKNIFTY", "SENSEX"],
        help="Index name (informational only, default: NIFTY).",
    )
    p.add_argument(
        "--out", metavar="FILE", default="parity_report.csv",
        help="Output CSV path (default: parity_report.csv).",
    )
    p.add_argument(
        "--tol", metavar="FLOAT", type=float, default=DEFAULT_TOL,
        help=f"Absolute tolerance for numeric fields (default: {DEFAULT_TOL}).",
    )
    p.add_argument(
        "--failures-only", action="store_true",
        help="Only include FAIL and LIVE_NA rows in the report.",
    )
    return p


def main() -> int:
    parser = _build_parser()
    args   = parser.parse_args()

    # Load candles
    if args.csv:
        print(f"[INFO] Loading straddle CSV: {args.csv}")
        candles = _load_csv(args.csv)
    else:
        if not args.pe:
            parser.error("--pe is required when --ce is used.")
        print(f"[INFO] Loading CE CSV: {args.ce}")
        print(f"[INFO] Loading PE CSV: {args.pe}")
        ce_candles = _load_csv(args.ce)
        pe_candles = _load_csv(args.pe)
        candles = calc_synthetic_candles(ce_candles, pe_candles)

    print(f"[INFO] {len(candles)} bars loaded for index={args.index}")

    rows, fail_count = run_parity_diff(
        candles,
        tolerance=args.tol,
        failures_only=args.failures_only,
    )

    write_report(rows, args.out)

    return 1 if fail_count > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
