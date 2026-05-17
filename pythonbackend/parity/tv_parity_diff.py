"""
TradingView Pine export vs Python engine — deterministic bar-by-bar diff.

Key distinction from parity/parity_diff.py
-------------------------------------------
  parity_diff.py     — compares reference_pine.py (our own Python reference) vs incremental engine.
                       Catches engine bugs only if reference_pine is also correct.
  tv_parity_diff.py  — compares ACTUAL TradingView Pine output vs the Python incremental engine.
                       Ground truth is the TradingView export, not reference_pine.py.

This is the authoritative parity check. If reference_pine.py and the engine agree but diverge
from TradingView, BOTH are wrong.

Usage
-----
From the pythonbackend/ directory:

    # Straddle CSV exported from TradingView with Pine indicator columns:
    python -m parity.tv_parity_diff --tv path/to/tv_export.csv

    # CE+PE separate CSVs (tool builds synthetic straddle; compares OHLC too):
    python -m parity.tv_parity_diff --tv path/to/tv_export.csv --ce ce.csv --pe pe.csv

    # Only failure rows, custom tolerance:
    python -m parity.tv_parity_diff --tv export.csv --failures-only --tol 0.5

    # Skip first N bars from diff output (warmup convergence):
    python -m parity.tv_parity_diff --tv export.csv --skip 28

TradingView CSV format
----------------------
TradingView's "Export chart data" produces a CSV whose column names depend on what
indicators are plotted. This tool accepts any of the following aliases (case-insensitive;
spaces, dots, and underscores are collapsed):

    time / datetime           → timestamp
    open, high, low, close    → OHLCV (used as Python engine input)
    volume / vol              → volume
    rsi                       → rsi
    roc                       → roc
    di+ / +di / plusdi        → plus_di
    di- / -di / minusdi       → minus_di
    adx                       → adx
    chop                      → chop
    atr                       → atr
    ema                       → ema
    vwap                      → vwap
    vwma                      → vwma
    supertrend                → supertrend_value
    t.mode / tmode            → tmode          (indicator regime)
    t.type / ttype            → ttype          (trade type)
    regime                    → regime         (price-action regime)
    ind.reg / indreg          → ind_reg        (indicator regime label)
    lead                      → lead           (CE vs PE leading leg)

Unknown columns are silently ignored.

Output CSV columns
------------------
    bar_index | timestamp | field | pine_value | py_value | delta | status

status values:
    PASS       — |pine - py| ≤ tolerance (or exact match for categoricals)
    FAIL       — divergence exceeds tolerance
    PINE_NA    — Pine value blank/na, Python has value  (Pine warmup edge)
    PY_NA      — Python is None, Pine has value         (engine under-computes)
    BOTH_NA    — both None (warmup, skipped by default)
    WARMUP     — bar index < --skip threshold (excluded unless --include-warmup)
    NO_PINE    — Pine column absent from TV CSV (field skipped)

EXIT CODES
----------
    0 — all checks pass
    1 — one or more FAIL rows
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import sys
from typing import Any, Optional

_HERE         = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

from app.strategy.incremental_engine import update_indicators_incremental, bootstrap_from_series
from app.strategy.regime_engine import (
    classify_indicator_regime,
    classify_price_regime,
    classify_trade_type,
    classify_ind_reg,
)
from app.strategy.constants import (
    INDICATOR_LENGTH,
    EMA_LENGTH,
    ROC_LENGTH,
    VWMA_LENGTH,
    SUPERTREND_FACTOR,
    SUPERTREND_PERIOD,
)
from parity.reference_pine import calc_synthetic_candles


# ---------------------------------------------------------------------------
# Column alias table
# ---------------------------------------------------------------------------

def _norm(s: str) -> str:
    """Normalize column name: lowercase, strip spaces/dots/underscores."""
    return re.sub(r"[\s._]+", "", s.strip().lower())


# Maps normalized TV column name → internal field name
_TV_ALIAS: dict[str, str] = {
    # Timestamp
    "time":          "timestamp",
    "datetime":      "timestamp",
    # OHLCV
    "open":          "open",
    "high":          "high",
    "low":           "low",
    "close":         "close",
    "volume":        "volume",
    "vol":           "volume",
    # Indicators
    "rsi":           "rsi",
    "roc":           "roc",
    "di+":           "plus_di",
    "+di":           "plus_di",
    "plusdi":        "plus_di",
    "di-":           "minus_di",
    "-di":           "minus_di",
    "minusdi":       "minus_di",
    "adx":           "adx",
    "chop":          "chop",
    "atr":           "atr",
    "ema":           "ema",
    "vwap":          "vwap",
    "vwma":          "vwma",
    "supertrend":    "supertrend_value",
    "supertrenddir": "supertrend_direction",
    # Regime / mode fields (custom Pine script columns)
    "tmode":         "tmode",
    "ttype":         "ttype",
    "regime":        "regime",
    "indreg":        "ind_reg",
    "lead":          "lead",
}

# Fields where Pine exports numeric values
_NUMERIC_FIELDS = {
    "rsi", "roc", "plus_di", "minus_di", "adx", "chop",
    "atr", "ema", "vwap", "vwma", "supertrend_value",
}

# Fields where Pine exports strings / categorical labels
_CATEGORICAL_FIELDS = {
    "supertrend_direction", "tmode", "ttype", "regime", "ind_reg", "lead",
}

# OHLCV fields compared only when CE+PE are also provided
_OHLCV_FIELDS = {"open", "high", "low", "close", "volume"}

# Default absolute tolerance for numeric fields.
# These are deliberately loose — tighter values will accumulate RMA state divergence.
# Use --tol to override globally; per-field values below override --tol.
_DEFAULT_TOL = 0.5

_FIELD_TOL: dict[str, float] = {
    "rsi":                 0.5,
    "roc":                 0.1,
    "plus_di":             0.5,
    "minus_di":            0.5,
    "adx":                 0.5,
    "chop":                0.5,
    "atr":                 0.5,
    "ema":                 0.5,
    "vwap":                1.0,
    "vwma":                0.5,
    "supertrend_value":    1.0,
    "supertrend_direction": 0.0,   # exact
    # OHLCV — must match exactly (same data source)
    "open":   0.01,
    "high":   0.01,
    "low":    0.01,
    "close":  0.01,
    "volume": 1.0,
}


# ---------------------------------------------------------------------------
# CSV parsing helpers
# ---------------------------------------------------------------------------

def _parse_float(v: str) -> Optional[float]:
    v = v.strip()
    if not v or v.lower() in ("na", "nan", "none", "null", "n/a", "—", "-", ""):
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _load_tv_csv(path: str) -> tuple[list[dict], dict[str, bool]]:
    """
    Parse TradingView CSV.

    Returns:
        bars          — list of dicts keyed by internal field name, one per row
        available     — set of internal field names found in the CSV headers
    """
    bars: list[dict] = []
    available: dict[str, bool] = {}

    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise ValueError(f"Empty or header-less CSV: {path}")

        # Build column → internal-name map for this file
        col_map: dict[str, str] = {}
        for raw_col in reader.fieldnames:
            internal = _TV_ALIAS.get(_norm(raw_col))
            if internal:
                col_map[raw_col] = internal
                available[internal] = True

        for row in reader:
            bar: dict[str, Any] = {}
            for raw_col, internal in col_map.items():
                raw_val = row.get(raw_col, "").strip()
                if internal in _NUMERIC_FIELDS or internal in _OHLCV_FIELDS:
                    bar[internal] = _parse_float(raw_val)
                else:
                    # Categorical: store as string, None if empty/na
                    if raw_val.lower() in ("na", "nan", "none", "null", "n/a", "—", "-", ""):
                        bar[internal] = None
                    else:
                        bar[internal] = raw_val
            bars.append(bar)

    return bars, available


def _load_ohlcv_csv(path: str) -> list[dict]:
    """
    Load a plain OHLCV CSV (CE or PE candles).
    Columns: timestamp, date, open, high, low, close, volume
    """
    candles: list[dict] = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise ValueError(f"Empty or header-less CSV: {path}")
        fields = {_norm(c): c for c in reader.fieldnames}

        def _col(*candidates: str) -> Optional[str]:
            for c in candidates:
                if c in fields:
                    return fields[c]
            return None

        ts_col   = _col("time", "datetime", "timestamp")
        dt_col   = _col("date")
        open_col = _col("open")
        high_col = _col("high")
        low_col  = _col("low")
        close_col = _col("close")
        vol_col  = _col("volume", "vol")

        for row in reader:
            ts = row.get(ts_col, "") if ts_col else ""
            dt = row.get(dt_col, ts)[:10] if dt_col else ts[:10]
            candles.append({
                "timestamp":    ts,
                "date":         dt,
                "open":         _parse_float(row.get(open_col, "0") if open_col else "0") or 0.0,
                "high":         _parse_float(row.get(high_col, "0") if high_col else "0") or 0.0,
                "low":          _parse_float(row.get(low_col, "0") if low_col else "0") or 0.0,
                "close":        _parse_float(row.get(close_col, "0") if close_col else "0") or 0.0,
                "total_volume": _parse_float(row.get(vol_col, "0") if vol_col else "0") or 0.0,
                "volume":       _parse_float(row.get(vol_col, "0") if vol_col else "0") or 0.0,
            })
    return candles


# ---------------------------------------------------------------------------
# Python engine runner
# ---------------------------------------------------------------------------

def _tv_bars_to_candles(tv_bars: list[dict]) -> list[dict]:
    """
    Convert TV bar dicts to the candle format expected by the incremental engine.
    Uses OHLCV from the TV CSV (same source as Pine — isolates algorithm from data).
    """
    candles: list[dict] = []
    for bar in tv_bars:
        ts = bar.get("timestamp", "")
        candles.append({
            "timestamp":    ts,
            "date":         ts[:10] if ts else "",
            "open":         bar.get("open") or 0.0,
            "high":         bar.get("high") or 0.0,
            "low":          bar.get("low") or 0.0,
            "close":        bar.get("close") or 0.0,
            "total_volume": bar.get("volume") or 0.0,
            "volume":       bar.get("volume") or 0.0,
        })
    return candles


def _run_python_engine(
    candles: list[dict],
) -> list[dict]:
    """
    Run the Python incremental engine over all candles.

    Uses bootstrap_from_series for the first INDICATOR_LENGTH+1 bars so that
    the RMA seed matches the live engine's warmup behavior (SMA of first N bars,
    not a cold single-value start).

    Returns one dict per bar with all indicator values keyed by internal field name.
    Bars before INDICATOR_LENGTH+1 return {} (insufficient warmup data).
    """
    from app.strategy.types import IndicatorSnapshot

    n = len(candles)
    snapshots: list[dict] = [{} for _ in range(n)]

    warmup_end = INDICATOR_LENGTH + 1  # index of first bar after bootstrap

    if n < warmup_end:
        return snapshots

    # Seed the state from the first warmup_end bars (SMA-based seeding)
    snap = bootstrap_from_series(candles[:warmup_end])

    # Record the warmup-end state
    snapshots[warmup_end - 1] = snap.to_dict()

    # Incremental updates from warmup_end onwards
    for i in range(warmup_end, n):
        snap = update_indicators_incremental(
            prev=snap,
            current_candle=candles[i],
            prev_candle=candles[i - 1],
        )
        snapshots[i] = snap.to_dict()

    return snapshots


def _compute_python_regime(
    snap_dict: dict,
    straddle_candle: dict,
    ce_candle: Optional[dict],
    pe_candle: Optional[dict],
) -> dict[str, Optional[Any]]:
    """
    Compute Python-side regime fields for one bar.

    Returns a dict with keys: ind_reg, tmode, regime, ttype, lead
    Keys for fields that require CE+PE but CE+PE were not provided will be None.
    """
    from app.strategy.types import IndicatorSnapshot, RecursiveState

    # Reconstruct IndicatorSnapshot from to_dict() output
    snap = IndicatorSnapshot(
        rsi=snap_dict.get("rsi"),
        roc=snap_dict.get("roc"),
        plus_di=snap_dict.get("plusDI"),
        minus_di=snap_dict.get("minusDI"),
        adx=snap_dict.get("adx"),
        chop=snap_dict.get("chop"),
        ema=snap_dict.get("ema"),
        vwap=snap_dict.get("vwap"),
        vwma=snap_dict.get("vwma"),
        supertrend=snap_dict.get("supertrend"),
        supertrend_direction=snap_dict.get("supertrendDir"),
    )

    # Indicator regime (no CE/PE needed)
    ind_reg_label = classify_ind_reg(snap)
    ind_reg_state = classify_indicator_regime(snap)
    tmode_val     = ind_reg_state.value if ind_reg_state else None

    result: dict[str, Optional[Any]] = {
        "ind_reg": ind_reg_label,
        "tmode":   tmode_val,
        "regime":  None,
        "ttype":   None,
        "lead":    None,
    }

    if ce_candle is None or pe_candle is None:
        return result

    # Price regime + trade type (requires CE+PE)
    ce_open  = ce_candle.get("open", 0.0) or 0.0
    pe_open  = pe_candle.get("open", 0.0) or 0.0
    ce_close = ce_candle.get("close", 0.0) or 0.0
    pe_close = pe_candle.get("close", 0.0) or 0.0

    ce_gain = ((ce_close - ce_open) / ce_open * 100.0) if ce_open else 0.0
    pe_gain = ((pe_close - pe_open) / pe_open * 100.0) if pe_open else 0.0

    combined_ltp  = ce_close + pe_close
    combined_open = ce_open  + pe_open

    price_regime = classify_price_regime(combined_ltp, combined_open, ce_gain, pe_gain)
    t_type       = classify_trade_type(
        ind_reg_state, snap.chop, combined_ltp, combined_open, ce_gain, pe_gain
    )

    lead = "CE" if ce_gain > pe_gain else ("PE" if pe_gain > ce_gain else "—")

    result["regime"] = price_regime.value
    result["ttype"]  = t_type
    result["lead"]   = lead

    return result


# ---------------------------------------------------------------------------
# Diff helpers
# ---------------------------------------------------------------------------

def _r(v: Any, digits: int = 4) -> Any:
    if v is None:
        return None
    try:
        f = float(v)
        return round(f, digits) if math.isfinite(f) else v
    except (TypeError, ValueError):
        return v


def _diff_one(
    field: str,
    pine_val: Any,
    py_val: Any,
    tol: float,
) -> dict[str, Any]:
    """Return a single diff record for one (bar, field) pair."""
    if pine_val is None and py_val is None:
        return {"field": field, "pine_value": None, "py_value": None,
                "delta": None, "status": "BOTH_NA"}

    if pine_val is None:
        return {"field": field, "pine_value": None, "py_value": _r(py_val),
                "delta": None, "status": "PINE_NA"}

    if py_val is None:
        return {"field": field, "pine_value": _r(pine_val), "py_value": None,
                "delta": None, "status": "PY_NA"}

    if field in _NUMERIC_FIELDS or field in _OHLCV_FIELDS:
        try:
            delta = abs(float(pine_val) - float(py_val))
        except (TypeError, ValueError):
            delta = None
        status = "PASS" if (delta is not None and delta <= tol) else "FAIL"
        return {"field": field, "pine_value": _r(pine_val), "py_value": _r(py_val),
                "delta": _r(delta, 6), "status": status}

    # Categorical
    match = str(pine_val).strip().upper() == str(py_val).strip().upper()
    return {"field": field, "pine_value": pine_val, "py_value": py_val,
            "delta": 0 if match else 1, "status": "PASS" if match else "FAIL"}


# Mapping from internal field name → key in IndicatorSnapshot.to_dict()
_SNAP_KEY: dict[str, str] = {
    "rsi":                 "rsi",
    "roc":                 "roc",
    "plus_di":             "plusDI",
    "minus_di":            "minusDI",
    "adx":                 "adx",
    "chop":                "chop",
    "ema":                 "ema",
    "vwap":                "vwap",
    "vwma":                "vwma",
    "supertrend_value":    "supertrend",
    "supertrend_direction": "supertrendDir",
}

# Ordered list of diffable fields (controls output row order)
_DIFF_FIELDS_ORDERED = [
    # OHLCV — data-source check first
    "open", "high", "low", "close", "volume",
    # Indicators
    "rsi", "roc", "plus_di", "minus_di", "adx", "chop", "atr",
    "ema", "vwap", "vwma", "supertrend_value", "supertrend_direction",
    # Regime
    "ind_reg", "tmode", "regime", "ttype", "lead",
]


# ---------------------------------------------------------------------------
# Main diff engine
# ---------------------------------------------------------------------------

def run_tv_parity_diff(
    tv_bars: list[dict],
    available: dict[str, bool],
    py_snaps: list[dict],
    py_regimes: list[dict],
    ce_candles: Optional[list[dict]],
    pe_candles: Optional[list[dict]],
    synthetic_py: Optional[list[dict]],
    tolerance: float,
    skip_bars: int,
    failures_only: bool,
    include_warmup: bool,
) -> tuple[list[dict], int]:
    """
    Core diff engine. Returns (rows, fail_count).

    Each row: bar_index | timestamp | field | pine_value | py_value | delta | status
    """
    rows: list[dict] = []
    fail_count = 0

    n = len(tv_bars)

    for i, bar in enumerate(tv_bars):
        ts = bar.get("timestamp", str(i))
        snap = py_snaps[i]
        regime = py_regimes[i]

        # Determine if this bar is still in warmup
        is_warmup = i < skip_bars

        for field in _DIFF_FIELDS_ORDERED:

            # Skip OHLCV comparison unless synthetic CE+PE were provided
            if field in _OHLCV_FIELDS and synthetic_py is None:
                continue

            # Skip if Pine didn't export this column
            if not available.get(field):
                if not failures_only:
                    rows.append({
                        "bar_index": i, "timestamp": ts,
                        "field": field, "pine_value": None,
                        "py_value": None, "delta": None, "status": "NO_PINE",
                    })
                continue

            if is_warmup and not include_warmup:
                if not failures_only:
                    rows.append({
                        "bar_index": i, "timestamp": ts,
                        "field": field, "pine_value": bar.get(field),
                        "py_value": None, "delta": None, "status": "WARMUP",
                    })
                continue

            # Get Pine value from TV bar
            pine_val = bar.get(field)

            # Get Python value
            if field in _OHLCV_FIELDS:
                # Compare TV CSV OHLCV against Python-built synthetic straddle
                py_val = (synthetic_py[i] or {}).get(field) if synthetic_py else None
            elif field in _SNAP_KEY:
                snap_key = _SNAP_KEY[field]
                py_val = snap.get(snap_key) if snap else None
            else:
                # Regime fields
                py_val = regime.get(field)

            tol = _FIELD_TOL.get(field, tolerance)
            diff = _diff_one(field, pine_val, py_val, tol)

            if diff["status"] == "FAIL":
                fail_count += 1

            if failures_only and diff["status"] not in ("FAIL", "PY_NA"):
                continue

            rows.append({"bar_index": i, "timestamp": ts, **diff})

    return rows, fail_count


# ---------------------------------------------------------------------------
# Report writer
# ---------------------------------------------------------------------------

_REPORT_COLS = ["bar_index", "timestamp", "field",
                "pine_value", "py_value", "delta", "status"]


def write_report(rows: list[dict], out_path: str) -> None:
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=_REPORT_COLS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"[INFO] Report written → {out_path}")


# ---------------------------------------------------------------------------
# Summary printer
# ---------------------------------------------------------------------------

def _print_summary(rows: list[dict], n_bars: int, skip_bars: int) -> None:
    from collections import defaultdict

    by_status: dict[str, int] = defaultdict(int)
    fail_by_field: dict[str, int] = defaultdict(int)
    first_fail_bar: dict[str, int] = {}

    for r in rows:
        by_status[r["status"]] += 1
        if r["status"] == "FAIL":
            f = r["field"]
            fail_by_field[f] += 1
            if f not in first_fail_bar:
                first_fail_bar[f] = r["bar_index"]

    compared_bars = n_bars - skip_bars
    print()
    print("=" * 60)
    print(f"  TV PARITY SUMMARY  ({n_bars} bars total, {skip_bars} warmup skipped, {compared_bars} compared)")
    print("=" * 60)
    for status in ("PASS", "FAIL", "PY_NA", "PINE_NA", "BOTH_NA", "WARMUP", "NO_PINE"):
        count = by_status.get(status, 0)
        if count:
            print(f"  {status:<12} {count}")
    if fail_by_field:
        print()
        print("  FAIL breakdown by field:")
        for field, count in sorted(fail_by_field.items(), key=lambda x: -x[1]):
            first = first_fail_bar.get(field, "?")
            print(f"    {field:<26} {count:>4} failures  (first at bar {first})")
    print("=" * 60)
    print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="TradingView Pine export vs Python engine — bar-by-bar diff.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument(
        "--tv", metavar="FILE", required=True,
        help="TradingView CSV export containing Pine indicator values + OHLCV.",
    )
    p.add_argument(
        "--ce", metavar="FILE",
        help="CE candle CSV (optional). Enables synthetic OHLC comparison + regime diff.",
    )
    p.add_argument(
        "--pe", metavar="FILE",
        help="PE candle CSV (required when --ce is provided).",
    )
    p.add_argument(
        "--out", metavar="FILE", default="tv_parity_report.csv",
        help="Output CSV path (default: tv_parity_report.csv).",
    )
    p.add_argument(
        "--tol", metavar="FLOAT", type=float, default=_DEFAULT_TOL,
        help=f"Global absolute tolerance for numeric fields (default: {_DEFAULT_TOL}).",
    )
    p.add_argument(
        "--skip", metavar="N", type=int, default=INDICATOR_LENGTH * 2,
        help=(
            f"Skip first N bars from diff output (warmup convergence). "
            f"Default: {INDICATOR_LENGTH * 2} (= 2 × INDICATOR_LENGTH for ADX warmup)."
        ),
    )
    p.add_argument(
        "--include-warmup", action="store_true",
        help="Include warmup bars in the report (status=WARMUP, not compared).",
    )
    p.add_argument(
        "--failures-only", action="store_true",
        help="Only include FAIL and PY_NA rows in the report.",
    )
    return p


def main() -> int:
    parser = _build_parser()
    args   = parser.parse_args()

    # --- Load TV CSV ---
    print(f"[INFO] Loading TV export: {args.tv}")
    tv_bars, available = _load_tv_csv(args.tv)
    print(f"[INFO] {len(tv_bars)} bars loaded. Pine columns found: {sorted(available)}")

    # --- Load CE+PE if provided ---
    ce_candles: Optional[list[dict]] = None
    pe_candles: Optional[list[dict]] = None
    synthetic_py: Optional[list[dict]] = None

    if args.ce:
        if not args.pe:
            parser.error("--pe is required when --ce is provided.")
        print(f"[INFO] Loading CE: {args.ce}")
        print(f"[INFO] Loading PE: {args.pe}")
        ce_candles = _load_ohlcv_csv(args.ce)
        pe_candles = _load_ohlcv_csv(args.pe)

        if len(ce_candles) != len(pe_candles):
            print(f"[WARN] CE ({len(ce_candles)}) and PE ({len(pe_candles)}) bar counts differ.")

        synthetic_py = calc_synthetic_candles(ce_candles, pe_candles)
        print(f"[INFO] Synthetic straddle built: {len(synthetic_py)} bars.")

        if len(synthetic_py) != len(tv_bars):
            print(f"[WARN] Synthetic bar count ({len(synthetic_py)}) ≠ TV bar count ({len(tv_bars)}). "
                  "OHLC comparison may be misaligned.")

        # Mark OHLCV fields as available for diff when synthetic is provided
        for f in _OHLCV_FIELDS:
            available[f] = True

    # --- Build Python engine candle list ---
    # Use OHLCV from TV CSV (same data Pine used) — isolates algorithm from data source.
    # If CE+PE are also provided, the synthetic_py is used for OHLC comparison only.
    engine_candles = _tv_bars_to_candles(tv_bars)

    # --- Run Python incremental engine ---
    print(f"[INFO] Running Python engine on {len(engine_candles)} bars…")
    py_snaps = _run_python_engine(engine_candles)

    # --- Run Python regime computation ---
    py_regimes: list[dict] = []
    for i, snap in enumerate(py_snaps):
        if not snap:
            py_regimes.append({})
            continue
        ce_c = ce_candles[i] if ce_candles and i < len(ce_candles) else None
        pe_c = pe_candles[i] if pe_candles and i < len(pe_candles) else None
        py_regimes.append(_compute_python_regime(snap, engine_candles[i], ce_c, pe_c))

    # --- Run diff ---
    print(f"[INFO] Running diff (skip_bars={args.skip}, tol={args.tol})…")
    rows, fail_count = run_tv_parity_diff(
        tv_bars       = tv_bars,
        available     = available,
        py_snaps      = py_snaps,
        py_regimes    = py_regimes,
        ce_candles    = ce_candles,
        pe_candles    = pe_candles,
        synthetic_py  = synthetic_py,
        tolerance     = args.tol,
        skip_bars     = args.skip,
        failures_only = args.failures_only,
        include_warmup = args.include_warmup,
    )

    # --- Output ---
    _print_summary(rows, len(tv_bars), args.skip)
    write_report(rows, args.out)

    return 1 if fail_count > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
