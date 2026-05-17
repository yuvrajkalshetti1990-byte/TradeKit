"""
Synthetic OHLC Parity Audit — prove CE+PE straddle construction matches TradingView.

Purpose
-------
Before any indicator parity work, prove that the synthetic straddle candles
the Python engine builds from Fyers CE+PE data match TradingView's straddle OHLC.

If OHLC doesn't match, ALL downstream indicator comparisons are meaningless.

Critical bug surfaced by this audit
------------------------------------
`align_and_build_straddle()` in `data_engine.py` computes straddle high/low as:
    str_high = max(str_open, str_close)   ← candle BODY, not true H
    str_low  = min(str_open, str_close)   ← candle BODY, not true L

Pine Script builds the straddle as:
    str_high = ce_high + pe_high          ← true combined high
    str_low  = ce_low  + pe_low           ← true combined low

This audit exposes the delta between these two interpretations.
It also shows what `ce_high + pe_high` would be, so the ATR / SuperTrend
impact can be measured independently.

Output CSV columns
------------------
    timestamp
    tv_open  | py_open  | open_delta  | open_match
    tv_high  | py_high  | high_delta  | high_match
    tv_low   | py_low   | low_delta   | low_match
    tv_close | py_close | close_delta | close_match
    py_high_correct  (= ce_high + pe_high, what engine SHOULD compute)
    py_low_correct   (= ce_low  + pe_low)
    high_correct_delta  (tv_high vs py_high_correct)
    low_correct_delta   (tv_low  vs py_low_correct)
    ohlc_match  (all 4 within tolerance)
    note

A second CSV (<out>_body_vs_wick.csv) shows the body-vs-wick divergence
per bar so its downstream indicator impact can be quantified.

Usage
-----
    cd pythonbackend
    python -m parity.ohlc_audit --tv tv_straddle.csv --ce ce.csv --pe pe.csv
    python -m parity.ohlc_audit --tv tv.csv --ce ce.csv --pe pe.csv --tol 0.5 --out ohlc_report.csv

Input formats
-------------
TV straddle CSV:  time/open/high/low/close (plus any indicator columns — ignored)
CE/PE CSV:        timestamp/date, open, high, low, close, volume

Tolerances
----------
Default: 0.5 points. Use --tol to override.
Open/Close: tight (should be identical if data source matches).
High/Low: will show structural divergence due to body-vs-wick computation.

EXIT CODES
----------
    0 — open/close match within tolerance (data source aligned)
    1 — open or close mismatch (data source divergence confirmed)
    Note: high/low mismatches due to the known bug are reported but do NOT
          affect the exit code — they are expected until the bug is fixed.
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import sys
from datetime import datetime, timezone, timedelta
from typing import Optional

_HERE         = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

IST = timezone(timedelta(hours=5, minutes=30))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _norm_col(s: str) -> str:
    return re.sub(r"[\s._]+", "", s.strip().lower())


def _find_col(fieldnames: list[str], *candidates: str) -> Optional[str]:
    for col in fieldnames:
        if _norm_col(col) in candidates:
            return col
    return None


def _pf(v: str) -> Optional[float]:
    v = v.strip()
    if not v or v.lower() in ("na", "nan", "none", "null"):
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _norm_ts(raw: str) -> str:
    """Normalise timestamp to 'YYYY-MM-DD HH:MM:SS' for joining."""
    raw = raw.strip()
    if not raw:
        return raw
    # Unix epoch
    if re.fullmatch(r"\d+(\.\d+)?", raw):
        dt = datetime.fromtimestamp(float(raw), tz=IST)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    # Strip T separator and timezone suffix for comparison
    raw = raw.replace("T", " ")
    raw = re.sub(r"\+\d{2}:\d{2}$", "", raw).strip()
    return raw[:19]  # YYYY-MM-DD HH:MM:SS


# ---------------------------------------------------------------------------
# CSV loaders
# ---------------------------------------------------------------------------

def _load_tv_straddle(path: str) -> list[dict]:
    """Load TradingView straddle OHLC CSV."""
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fn = list(reader.fieldnames or [])
        ts_col    = _find_col(fn, "time", "datetime", "timestamp")
        open_col  = _find_col(fn, "open")
        high_col  = _find_col(fn, "high")
        low_col   = _find_col(fn, "low")
        close_col = _find_col(fn, "close")

        for row in reader:
            ts_raw = row.get(ts_col, "") if ts_col else ""
            rows.append({
                "ts_raw":  ts_raw,
                "ts_norm": _norm_ts(ts_raw),
                "open":    _pf(row.get(open_col,  "") if open_col  else ""),
                "high":    _pf(row.get(high_col,  "") if high_col  else ""),
                "low":     _pf(row.get(low_col,   "") if low_col   else ""),
                "close":   _pf(row.get(close_col, "") if close_col else ""),
            })
    return rows


def _load_fyers_leg(path: str) -> list[dict]:
    """Load Fyers CE or PE candle CSV."""
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fn = list(reader.fieldnames or [])
        ts_col    = _find_col(fn, "date", "time", "datetime", "timestamp")
        open_col  = _find_col(fn, "open")
        high_col  = _find_col(fn, "high")
        low_col   = _find_col(fn, "low")
        close_col = _find_col(fn, "close")
        vol_col   = _find_col(fn, "volume", "vol")

        for row in reader:
            ts_raw = row.get(ts_col, "") if ts_col else ""
            rows.append({
                "ts_raw":  ts_raw,
                "ts_norm": _norm_ts(ts_raw),
                "open":    _pf(row.get(open_col,  "") if open_col  else "") or 0.0,
                "high":    _pf(row.get(high_col,  "") if high_col  else "") or 0.0,
                "low":     _pf(row.get(low_col,   "") if low_col   else "") or 0.0,
                "close":   _pf(row.get(close_col, "") if close_col else "") or 0.0,
                "volume":  _pf(row.get(vol_col,   "") if vol_col   else "") or 0.0,
            })
    return rows


# ---------------------------------------------------------------------------
# Straddle builders
# ---------------------------------------------------------------------------

def _build_engine_straddle(ce: dict, pe: dict) -> dict:
    """
    Reproduce what align_and_build_straddle() currently computes.
    This is the BUGGY version: high = max(open, close), low = min(open, close).
    """
    str_open  = ce["open"]  + pe["open"]
    str_close = ce["close"] + pe["close"]
    return {
        "open":  str_open,
        "high":  max(str_open, str_close),   # bug: body only
        "low":   min(str_open, str_close),   # bug: body only
        "close": str_close,
    }


def _build_correct_straddle(ce: dict, pe: dict) -> dict:
    """
    Correct straddle: open/close same, but high = ce_high+pe_high, low = ce_low+pe_low.
    This is what Pine Script computes.
    """
    return {
        "open":  ce["open"]  + pe["open"],
        "high":  ce["high"]  + pe["high"],
        "low":   ce["low"]   + pe["low"],
        "close": ce["close"] + pe["close"],
    }


# ---------------------------------------------------------------------------
# Diff + report
# ---------------------------------------------------------------------------

_REPORT_COLS = [
    "bar_index", "timestamp",
    "tv_open",  "py_open",  "open_delta",  "open_match",
    "tv_high",  "py_high",  "high_delta",  "high_match",
    "tv_low",   "py_low",   "low_delta",   "low_match",
    "tv_close", "py_close", "close_delta", "close_match",
    "py_high_correct", "py_low_correct",
    "high_correct_delta", "low_correct_delta",
    "ohlc_match", "note",
]

_BODY_WICK_COLS = [
    "bar_index", "timestamp",
    "py_high_body", "py_high_correct", "high_body_vs_wick_delta",
    "py_low_body",  "py_low_correct",  "low_body_vs_wick_delta",
    "note",
]


def _r4(v: Optional[float]) -> Optional[float]:
    if v is None:
        return None
    return round(v, 4)


def run_ohlc_audit(
    tv_rows: list[dict],
    ce_rows: list[dict],
    pe_rows: list[dict],
    tol: float,
    out_path: str,
    body_wick_path: str,
) -> tuple[int, int]:
    """
    Run the OHLC audit. Returns (open_close_fails, high_low_fails).
    open_close_fails: genuine data-source mismatches
    high_low_fails:   expected structural divergence (body vs wick)
    """
    # Build lookup by normalised timestamp
    ce_by_ts = {r["ts_norm"]: r for r in ce_rows}
    pe_by_ts = {r["ts_norm"]: r for r in pe_rows}

    oc_fails = 0
    hl_fails = 0

    rows_out = []
    bw_rows  = []

    for i, tv in enumerate(tv_rows):
        ts = tv["ts_norm"]
        ce = ce_by_ts.get(ts)
        pe = pe_by_ts.get(ts)

        note = ""
        if ce is None and pe is None:
            note = "BOTH_CE_PE_MISSING"
        elif ce is None:
            note = "CE_MISSING"
        elif pe is None:
            note = "PE_MISSING"

        if ce is None or pe is None:
            rows_out.append({
                "bar_index": i, "timestamp": ts,
                "tv_open": tv["open"],  "py_open": None,  "open_delta": None,  "open_match": "NO_DATA",
                "tv_high": tv["high"],  "py_high": None,  "high_delta": None,  "high_match": "NO_DATA",
                "tv_low":  tv["low"],   "py_low":  None,  "low_delta":  None,  "low_match":  "NO_DATA",
                "tv_close":tv["close"], "py_close":None,  "close_delta":None,  "close_match":"NO_DATA",
                "py_high_correct": None, "py_low_correct": None,
                "high_correct_delta": None, "low_correct_delta": None,
                "ohlc_match": "NO_DATA", "note": note,
            })
            oc_fails += 1
            continue

        eng = _build_engine_straddle(ce, pe)
        cor = _build_correct_straddle(ce, pe)

        def _delta(a, b):
            if a is None or b is None:
                return None
            return round(abs(a - b), 4)

        def _match(delta, t):
            if delta is None:
                return "NO_DATA"
            return "PASS" if delta <= t else "FAIL"

        open_d  = _delta(tv["open"],  eng["open"])
        high_d  = _delta(tv["high"],  eng["high"])
        low_d   = _delta(tv["low"],   eng["low"])
        close_d = _delta(tv["close"], eng["close"])

        high_cor_d = _delta(tv["high"], cor["high"])
        low_cor_d  = _delta(tv["low"],  cor["low"])

        open_m  = _match(open_d,  tol)
        high_m  = _match(high_d,  tol)
        low_m   = _match(low_d,   tol)
        close_m = _match(close_d, tol)

        if open_m  == "FAIL": oc_fails += 1
        if close_m == "FAIL": oc_fails += 1
        if high_m  == "FAIL": hl_fails += 1
        if low_m   == "FAIL": hl_fails += 1

        ohlc_all = all(x == "PASS" for x in [open_m, high_m, low_m, close_m])

        # Note for high/low divergence: is it the known bug?
        hl_note = ""
        if high_d and high_d > tol:
            body_wick = round((cor["high"] - eng["high"]), 4)
            hl_note = f"HIGH_BUG: body={_r4(eng['high'])} correct={_r4(cor['high'])} diff={body_wick}"

        rows_out.append({
            "bar_index": i, "timestamp": ts,
            "tv_open":   _r4(tv["open"]),  "py_open":  _r4(eng["open"]),
            "open_delta": open_d,          "open_match": open_m,
            "tv_high":   _r4(tv["high"]),  "py_high":  _r4(eng["high"]),
            "high_delta": high_d,          "high_match": high_m,
            "tv_low":    _r4(tv["low"]),   "py_low":   _r4(eng["low"]),
            "low_delta":  low_d,           "low_match":  low_m,
            "tv_close":  _r4(tv["close"]), "py_close": _r4(eng["close"]),
            "close_delta": close_d,        "close_match": close_m,
            "py_high_correct": _r4(cor["high"]),
            "py_low_correct":  _r4(cor["low"]),
            "high_correct_delta": high_cor_d,
            "low_correct_delta":  low_cor_d,
            "ohlc_match": "PASS" if ohlc_all else "FAIL",
            "note": hl_note,
        })

        # Body-vs-wick comparison
        bw_rows.append({
            "bar_index": i, "timestamp": ts,
            "py_high_body":    _r4(eng["high"]),
            "py_high_correct": _r4(cor["high"]),
            "high_body_vs_wick_delta": _r4(cor["high"] - eng["high"]),
            "py_low_body":     _r4(eng["low"]),
            "py_low_correct":  _r4(cor["low"]),
            "low_body_vs_wick_delta":  _r4(eng["low"] - cor["low"]),
            "note": "CE+PE body only" if eng["high"] != cor["high"] else "",
        })

    # Write reports
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=_REPORT_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows_out)

    with open(body_wick_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=_BODY_WICK_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(bw_rows)

    return oc_fails, hl_fails


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Synthetic OHLC parity audit: TV straddle vs Python CE+PE construction.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--tv",  metavar="FILE", required=True,
                   help="TradingView straddle CSV (open, high, low, close).")
    p.add_argument("--ce",  metavar="FILE", required=True,
                   help="Fyers CE candle CSV.")
    p.add_argument("--pe",  metavar="FILE", required=True,
                   help="Fyers PE candle CSV.")
    p.add_argument("--tol", metavar="FLOAT", type=float, default=0.5,
                   help="Absolute tolerance for OHLC comparison (default: 0.5).")
    p.add_argument("--out", metavar="FILE", default="ohlc_audit.csv",
                   help="Main output CSV (default: ohlc_audit.csv).")
    return p


def main() -> int:
    args = _build_parser().parse_args()

    print(f"[INFO] Loading TV:       {args.tv}")
    print(f"[INFO] Loading Fyers CE: {args.ce}")
    print(f"[INFO] Loading Fyers PE: {args.pe}")

    tv_rows = _load_tv_straddle(args.tv)
    ce_rows = _load_fyers_leg(args.ce)
    pe_rows = _load_fyers_leg(args.pe)

    print(f"[INFO] Bars — TV: {len(tv_rows)}  CE: {len(ce_rows)}  PE: {len(pe_rows)}")

    bw_path = args.out.replace(".csv", "_body_vs_wick.csv")
    if bw_path == args.out:
        bw_path = args.out + "_body_vs_wick.csv"

    oc_fails, hl_fails = run_ohlc_audit(
        tv_rows, ce_rows, pe_rows,
        tol=args.tol,
        out_path=args.out,
        body_wick_path=bw_path,
    )

    total_bars = len(tv_rows)

    print()
    print("=" * 62)
    print("  SYNTHETIC OHLC AUDIT SUMMARY")
    print("=" * 62)
    print(f"  Bars compared             : {total_bars}")
    print(f"  Open/Close failures       : {oc_fails}  ← DATA SOURCE DIVERGENCE")
    print(f"  High/Low failures (engine): {hl_fails}  ← EXPECTED (body-vs-wick bug)")
    print(f"  Main report               → {args.out}")
    print(f"  Body-vs-wick report       → {bw_path}")
    print()
    if hl_fails > 0:
        print("  KNOWN BUG: align_and_build_straddle() computes")
        print("    str_high = max(str_open, str_close)  [candle body]")
        print("    str_low  = min(str_open, str_close)  [candle body]")
        print("  Pine Script uses:")
        print("    str_high = ce_high + pe_high  [true combined wick]")
        print("    str_low  = ce_low  + pe_low   [true combined wick]")
        print("  This inflates ATR and shifts SuperTrend bands.")
        print("  Fix is blocked until OHLC parity is agreed.")
        print()
    if oc_fails == 0:
        print("  VERDICT: Open/Close PASS — data source is aligned.")
        print("           Safe to proceed to indicator parity.")
    else:
        print("  VERDICT: FAIL — Open/Close diverge. DATA SOURCE IS WRONG.")
        print("           Do NOT proceed to indicator parity.")
    print("=" * 62)

    return 1 if oc_fails > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
