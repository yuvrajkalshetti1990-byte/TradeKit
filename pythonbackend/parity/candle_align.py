"""
Candle alignment audit — Python engine buffer vs TradingView Pine export.

PURPOSE
-------
Prove whether Python and Pine are operating on identical candle history.
Run this BEFORE debugging any indicator formula. If raw OHLC differs, the
root cause is upstream data alignment, not indicator math.

THREE PASSES
------------
  Pass A — CE parity:        --ce  close  vs engine ce_close
  Pass B — PE parity:        --pe  close  vs engine pe_close
  Pass C — Synthetic parity: --tv  close  vs engine synthetic close

Passes A and B require separate CE/PE CSV files (from Fyers or TV).
Pass C always runs if --tv is supplied.

FIXED TIME WINDOW
-----------------
Always use --from and --to to pin both sides to the same bars.
Floating "last N bars" comparisons allow off-by-one shifts to survive.

CLOSEDNESS VERIFICATION
-----------------------
For every bar in the engine window the output shows:
  is_live   — whether that bar == engine's current_time (may be partial)
All other bars in the buffer were fetched after the bar closed (the runner
wakes at bar_open + tf + 3s). is_live=True on a non-last bar is a bug.

HOW TO USE
----------
  cd pythonbackend

  # Synthetic parity only:
  python -m parity.candle_align \\
    --tv  tv_export.csv \\
    --from "2026-05-15 14:00:00" --to "2026-05-15 15:00:00"

  # All three passes:
  python -m parity.candle_align \\
    --tv  tv_synthetic.csv \\
    --ce  fyers_ce.csv \\
    --pe  fyers_pe.csv \\
    --from "2026-05-15 09:20:00" --to "2026-05-15 15:30:00"

INPUT FORMATS
-------------
TradingView synthetic export (--tv):
  Columns (case-insensitive): time, open, high, low, close
  time: Unix epoch OR "YYYY-MM-DD HH:MM" OR ISO string (IST assumed if no tz)

Fyers CE/PE candle history (--ce / --pe):
  Columns: date, open, high, low, close
  date: "YYYY-MM-DD HH:MM:SS" IST (no tz suffix) OR Unix epoch

EXIT CODES
----------
  0 — all active passes PASS (within tolerance)
  1 — any mismatch, gap, duplicate, or missing timestamp
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from datetime import datetime, timezone, timedelta
from typing import Optional

try:
    import urllib.request as _ur
    import json as _json
    def _get_json(url: str) -> dict:
        with _ur.urlopen(url, timeout=10) as r:
            return _json.loads(r.read())
except Exception:
    def _get_json(_url: str) -> dict:  # type: ignore[misc]
        raise RuntimeError("urllib unavailable")

IST = timezone(timedelta(hours=5, minutes=30))
CLOSE_TOLERANCE = 0.05   # absolute rupee tolerance for close match


# ---------------------------------------------------------------------------
# Timestamp parsing
# ---------------------------------------------------------------------------

def _parse_ts(raw: str) -> Optional[datetime]:
    """Parse TV or Fyers timestamp to IST-aware datetime."""
    raw = raw.strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", raw):
        return datetime.fromtimestamp(float(raw), tz=IST)
    fmts = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
    ]
    for fmt in fmts:
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=IST)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=IST)
    except ValueError:
        pass
    return None


def _minute_key(dt: Optional[datetime]) -> str:
    """Minute-precision key used for alignment: 'YYYY-MM-DD HH:MM'."""
    if dt is None:
        return ""
    return dt.astimezone(IST).strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------
# CSV loaders
# ---------------------------------------------------------------------------

def _norm_col(s: str) -> str:
    return re.sub(r"[\s._-]+", "", s.strip().lower())


def _find_col(fieldnames: list[str], *candidates: str) -> Optional[str]:
    for col in fieldnames:
        if _norm_col(col) in candidates:
            return col
    return None


def _safe_float(s: str) -> Optional[float]:
    try:
        return float(s.strip())
    except (ValueError, AttributeError):
        return None


def _load_csv(path: str, ts_candidates: tuple, close_candidates: tuple) -> list[dict]:
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fn = reader.fieldnames or []
        ts_col    = _find_col(fn, *ts_candidates)
        open_col  = _find_col(fn, "open")
        high_col  = _find_col(fn, "high")
        low_col   = _find_col(fn, "low")
        close_col = _find_col(fn, *close_candidates)
        for row in reader:
            raw_ts = row.get(ts_col, "") if ts_col else ""
            dt = _parse_ts(raw_ts)
            rows.append({
                "raw_ts": raw_ts,
                "dt":     dt,
                "key":    _minute_key(dt),
                "open":   _safe_float(row.get(open_col,  "") if open_col  else ""),
                "high":   _safe_float(row.get(high_col,  "") if high_col  else ""),
                "low":    _safe_float(row.get(low_col,   "") if low_col   else ""),
                "close":  _safe_float(row.get(close_col, "") if close_col else ""),
            })
    return rows


def _load_tv_csv(path: str) -> list[dict]:
    return _load_csv(
        path,
        ts_candidates=("time", "datetime", "timestamp"),
        close_candidates=("close",),
    )


def _load_fyers_csv(path: str) -> list[dict]:
    return _load_csv(
        path,
        ts_candidates=("date", "time", "datetime", "timestamp"),
        close_candidates=("close",),
    )


# ---------------------------------------------------------------------------
# Engine candle fetch
# ---------------------------------------------------------------------------

def _load_engine(host: str, index: str, label: str,
                 from_ts: Optional[str], to_ts: Optional[str],
                 bars: int) -> tuple[list[dict], dict]:
    """
    Fetch candle-debug endpoint. Returns (candles_list, meta_dict).
    Each candle dict has: key, date, open, high, low, close,
                          ce_open, ce_close, pe_open, pe_close, is_live
    """
    params = f"index={index}&label={label}"
    if from_ts:
        params += f"&from_ts={_url_encode(from_ts)}"
    if to_ts:
        params += f"&to_ts={_url_encode(to_ts)}"
    if not (from_ts or to_ts):
        params += f"&bars={bars}"

    url = f"{host}/api/v1/strategy/candle-debug?{params}"
    resp = _get_json(url)
    if resp.get("status") != "success":
        raise RuntimeError(f"Engine error: {resp}")

    d = resp["data"]
    candles = []
    for c in d.get("candles", []):
        raw = c.get("date", "")
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)
        except Exception:
            dt = None
        candles.append({
            "raw_ts":   raw,
            "dt":       dt,
            "key":      _minute_key(dt),
            "open":     c.get("open"),
            "high":     c.get("high"),
            "low":      c.get("low"),
            "close":    c.get("close"),
            "ce_open":  c.get("ce_open"),
            "ce_close": c.get("ce_close"),
            "pe_open":  c.get("pe_open"),
            "pe_close": c.get("pe_close"),
            "is_live":  c.get("is_live", False),
        })
    return candles, d


def _url_encode(s: str) -> str:
    return s.replace(" ", "%20").replace(":", "%3A")


# ---------------------------------------------------------------------------
# Range filter
# ---------------------------------------------------------------------------

def _filter_by_range(rows: list[dict], from_ts: Optional[str],
                     to_ts: Optional[str]) -> list[dict]:
    if not (from_ts or to_ts):
        return rows
    dt_from = _parse_ts(from_ts) if from_ts else None
    dt_to   = _parse_ts(to_ts)   if to_ts   else None
    out = []
    for r in rows:
        dt = r.get("dt")
        if dt is None:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        if dt_from and dt < dt_from:
            continue
        if dt_to   and dt > dt_to:
            continue
        out.append(r)
    return out


# ---------------------------------------------------------------------------
# Comparison pass
# ---------------------------------------------------------------------------

def _run_pass(
    pass_label: str,
    ref_rows: list[dict],   # TV / Fyers reference
    ref_close_key: str,     # "close" for TV/Fyers CSVs
    py_rows: list[dict],    # engine candles
    py_close_key: str,      # "close", "ce_close", or "pe_close"
) -> int:
    """
    Print side-by-side comparison. Returns mismatch count.
    ref_rows and py_rows are already range-filtered.
    """
    # Build lookup from minute-key → row
    ref_by_key: dict[str, dict] = {}
    for r in ref_rows:
        if r.get("key"):
            ref_by_key[r["key"]] = r

    py_by_key: dict[str, dict] = {}
    for r in py_rows:
        if r.get("key"):
            py_by_key[r["key"]] = r

    all_keys = sorted(set(ref_by_key) | set(py_by_key))
    if not all_keys:
        print(f"  [WARN] No bars to compare in pass {pass_label}")
        return 0

    mismatches = 0
    missing_ref = []
    missing_py  = []

    hdr = (f"  {'TIMESTAMP':<20} {'REF_CLOSE':>10} {'PY_CLOSE':>10} "
           f"{'DELTA':>9} {'IS_LIVE':>8}  RESULT")
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))

    for key in all_keys:
        ref = ref_by_key.get(key)
        py  = py_by_key.get(key)

        if ref is None:
            missing_ref.append(key)
            is_live_s = "Y" if py and py.get("is_live") else "N"
            print(f"  {key:<20} {'---':>10} {py[py_close_key] or 'None':>10} "
                  f"{'---':>9} {is_live_s:>8}  MISSING_REF")
            mismatches += 1
            continue

        if py is None:
            missing_py.append(key)
            ref_c = ref.get(ref_close_key)
            ref_s = f"{ref_c:10.4f}" if ref_c is not None else f"{'None':>10}"
            print(f"  {key:<20} {ref_s} {'---':>10} {'---':>9} {'?':>8}  MISSING_PY")
            mismatches += 1
            continue

        ref_c = ref.get(ref_close_key)
        py_c  = py.get(py_close_key)
        is_live_s = "Y" if py.get("is_live") else "N"

        if ref_c is None or py_c is None:
            delta_s = "None"
            result  = "NO_DATA"
            mismatches += 1
        else:
            delta = round(py_c - ref_c, 4)
            delta_s = f"{delta:+9.4f}"
            result  = "OK" if abs(delta) <= CLOSE_TOLERANCE else f"FAIL"
            if result == "FAIL":
                mismatches += 1

        ref_s = f"{ref_c:10.4f}" if ref_c is not None else f"{'None':>10}"
        py_s  = f"{py_c:10.4f}"  if py_c  is not None else f"{'None':>10}"

        print(f"  {key:<20} {ref_s} {py_s} {delta_s:>9} {is_live_s:>8}  {result}")

    if missing_ref:
        print(f"\n  EXTRA in Python (not in reference): {missing_ref}")
    if missing_py:
        print(f"  MISSING from Python: {missing_py}")

    return mismatches


# ---------------------------------------------------------------------------
# Main runner
# ---------------------------------------------------------------------------

def _run(args: argparse.Namespace) -> int:
    overall_fail = 0

    print(f"[INFO] Fetching engine: {args.host} | {args.index}/{args.label}")
    engine_candles, meta = _load_engine(
        args.host, args.index, args.label,
        args.from_ts, args.to_ts, args.bars,
    )

    # Print buffer health
    print(f"[INFO] Engine total buffer: {meta['total_buffer_bars']} bars")
    print(f"[INFO] Engine window returned: {meta['bars_returned']} bars")
    print(f"[INFO] gap_count={meta['gap_count']}  duplicate_count={meta['duplicate_count']}")
    print(f"[INFO] last_candle_is_live={meta['last_candle_is_live']}")
    if meta['gap_count']:
        for g in meta.get('gap_flags', []):
            print(f"  [GAP] bar {g['bar_index']}: {g['prev_date']} → {g['curr_date']} "
                  f"({g['gap_seconds']}s, expected {g['expected_seconds']}s)")
    if meta['duplicate_count']:
        print(f"  [DUPE] {meta.get('duplicate_flags', [])}")
    if meta['gap_count'] or meta['duplicate_count']:
        overall_fail = 1
    print()

    # --- Pass C — Synthetic (always) ---
    if args.tv:
        print("=" * 70)
        print("  PASS C — SYNTHETIC CLOSE PARITY (TV vs Python engine)")
        print("=" * 70)
        tv_rows = _load_tv_csv(args.tv)
        tv_filtered = _filter_by_range(tv_rows, args.from_ts, args.to_ts)
        print(f"  TV rows in range: {len(tv_filtered)}  |  Engine bars: {len(engine_candles)}\n")
        n = _run_pass("C-Synthetic", tv_filtered, "close", engine_candles, "close")
        overall_fail |= (1 if n > 0 else 0)
        print(f"\n  Pass C result: {'PASS' if n == 0 else f'FAIL ({n} mismatches)'}\n")

    # --- Pass A — CE ---
    if args.ce:
        print("=" * 70)
        print("  PASS A — CE CLOSE PARITY (Fyers CE vs Python engine ce_close)")
        print("=" * 70)
        ce_rows = _load_fyers_csv(args.ce)
        ce_filtered = _filter_by_range(ce_rows, args.from_ts, args.to_ts)
        print(f"  CE rows in range: {len(ce_filtered)}  |  Engine bars: {len(engine_candles)}\n")
        n = _run_pass("A-CE", ce_filtered, "close", engine_candles, "ce_close")
        overall_fail |= (1 if n > 0 else 0)
        print(f"\n  Pass A result: {'PASS' if n == 0 else f'FAIL ({n} mismatches)'}\n")

    # --- Pass B — PE ---
    if args.pe:
        print("=" * 70)
        print("  PASS B — PE CLOSE PARITY (Fyers PE vs Python engine pe_close)")
        print("=" * 70)
        pe_rows = _load_fyers_csv(args.pe)
        pe_filtered = _filter_by_range(pe_rows, args.from_ts, args.to_ts)
        print(f"  PE rows in range: {len(pe_filtered)}  |  Engine bars: {len(engine_candles)}\n")
        n = _run_pass("B-PE", pe_filtered, "close", engine_candles, "pe_close")
        overall_fail |= (1 if n > 0 else 0)
        print(f"\n  Pass B result: {'PASS' if n == 0 else f'FAIL ({n} mismatches)'}\n")

    # --- Final verdict ---
    print("=" * 70)
    print(f"  CANDLE PARITY VERDICT: {'PASS' if overall_fail == 0 else 'FAIL'}")
    print("=" * 70)

    return overall_fail


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Raw candle alignment audit: TV/Fyers vs Python engine.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--tv",    metavar="FILE",   help="TradingView synthetic CSV (time, open, high, low, close)")
    p.add_argument("--ce",    metavar="FILE",   help="Fyers CE candle CSV (date, open, high, low, close)")
    p.add_argument("--pe",    metavar="FILE",   help="Fyers PE candle CSV (date, open, high, low, close)")
    p.add_argument("--from",  metavar="TS",     dest="from_ts",
                   help='IST start, inclusive: "2026-05-15 14:00:00"')
    p.add_argument("--to",    metavar="TS",     dest="to_ts",
                   help='IST end, inclusive:   "2026-05-15 15:30:00"')
    p.add_argument("--index", metavar="INDEX",  default="NIFTY",
                   help="Index (default: NIFTY)")
    p.add_argument("--label", metavar="LABEL",  default="S3",
                   help="Strike label (default: S3 = ATM)")
    p.add_argument("--bars",  metavar="N",      default=20, type=int,
                   help="Fallback bars when --from/--to not supplied (default: 20)")
    p.add_argument("--host",  metavar="URL",    default="http://localhost:8000",
                   help="Backend base URL")
    return p


def main() -> int:
    args = _build_parser().parse_args()
    if not args.tv and not args.ce and not args.pe:
        print("ERROR: at least one of --tv, --ce, --pe is required.")
        return 2
    return _run(args)


if __name__ == "__main__":
    sys.exit(main())
