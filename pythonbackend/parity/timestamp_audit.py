"""
Timestamp Parity Audit — align TradingView, Fyers CE, and Fyers PE timestamps.

Purpose
-------
Reject any parity claim if timestamps differ between sources.
A "matching" RSI value at bar 42 means nothing if the three sources
are looking at different candles.

What this audit checks
----------------------
1. TV vs Fyers-CE: same bar count? same timestamps after normalization?
2. TV vs Fyers-PE: same timestamps?
3. CE vs PE: aligned 1:1 (alignment failures = missing straddle legs)?
4. Format: can every Fyers `date` string be parsed as IST datetime?
5. Engine match: does `date.isoformat()` (what the engine uses as the
   lookup key) match the raw Fyers `date` string exactly?
   If not, the engine silently drops that candle with a CANDLE_MISS warning.

Outputs
-------
Three CSV files:
  <out_prefix>_tv_vs_ce.csv      — TV timestamp vs Fyers CE, per bar
  <out_prefix>_ce_vs_pe.csv      — Fyers CE vs Fyers PE alignment
  <out_prefix>_engine_key.csv    — Fyers date string vs engine isoformat key

Console summary: gap counts, format issues, first mismatch bar.

Input CSV formats
-----------------
TradingView export:
    time column: Unix epoch (seconds) OR "YYYY-MM-DD HH:MM" OR ISO string
    All TradingView exports are in the chart's display timezone (typically UTC).
    NSE charts on TV are in IST; verify before running.

Fyers candle history (CE or PE):
    date column: "YYYY-MM-DD HH:MM:SS" in IST (no timezone suffix).
    This is how fyers_model.fetch_symbol_history returns candles.

Usage
-----
    cd pythonbackend
    python -m parity.timestamp_audit --tv tv.csv --ce ce.csv --pe pe.csv
    python -m parity.timestamp_audit --tv tv.csv --ce ce.csv --pe pe.csv --out-prefix audit_2026-05-15

EXIT CODES
----------
    0 — all timestamps match across all sources
    1 — mismatches or parse failures found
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
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# ---------------------------------------------------------------------------
# Timestamp normalisers
# ---------------------------------------------------------------------------

def _norm_tv_ts(raw: str) -> Optional[datetime]:
    """
    Normalise a TradingView 'time' column value to a timezone-aware IST datetime.

    TV export formats observed in the wild:
      - Unix epoch int/float as string: "1747275300"
      - "YYYY-MM-DD HH:MM" (IST, no seconds)
      - "YYYY-MM-DD HH:MM:SS"
      - ISO 8601 with Z or +HH:MM suffix
    """
    raw = raw.strip()
    if not raw:
        return None

    # Unix epoch (all-digit, optionally with decimal)
    if re.fullmatch(r"\d+(\.\d+)?", raw):
        ts = float(raw)
        return datetime.fromtimestamp(ts, tz=IST)

    # Try common datetime formats (assume IST if no tz info)
    fmts = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
    ]
    for fmt in fmts:
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.replace(tzinfo=IST)
        except ValueError:
            pass

    # ISO with timezone suffix
    try:
        return datetime.fromisoformat(raw).astimezone(IST)
    except ValueError:
        pass

    return None


def _norm_fyers_ts(raw: str) -> Optional[datetime]:
    """
    Normalise a Fyers candle 'date' field to a timezone-aware IST datetime.

    Fyers history API returns: "YYYY-MM-DD HH:MM:SS" (IST, no suffix).
    Some versions return Unix epoch as int.
    """
    raw = raw.strip()
    if not raw:
        return None

    if re.fullmatch(r"\d+(\.\d+)?", raw):
        return datetime.fromtimestamp(float(raw), tz=IST)

    for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"]:
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=IST)
        except ValueError:
            pass

    try:
        return datetime.fromisoformat(raw).astimezone(IST)
    except ValueError:
        pass

    return None


def _to_ist_str(dt: Optional[datetime]) -> str:
    """Format IST datetime as "YYYY-MM-DD HH:MM:SS IST" for display."""
    if dt is None:
        return "PARSE_FAIL"
    return dt.strftime("%Y-%m-%d %H:%M:%S IST")


# ---------------------------------------------------------------------------
# CSV loaders
# ---------------------------------------------------------------------------

def _norm_col(s: str) -> str:
    return re.sub(r"[\s._]+", "", s.strip().lower())


def _find_col(fieldnames: list[str], *candidates: str) -> Optional[str]:
    for col in fieldnames:
        if _norm_col(col) in candidates:
            return col
    return None


def _load_tv(path: str) -> list[dict]:
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fn = reader.fieldnames or []
        ts_col = _find_col(fn, "time", "datetime", "timestamp")
        for row in reader:
            raw = row.get(ts_col, "") if ts_col else ""
            rows.append({"raw": raw, "dt": _norm_tv_ts(raw)})
    return rows


def _load_fyers(path: str) -> list[dict]:
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fn = reader.fieldnames or []
        ts_col = _find_col(fn, "date", "time", "datetime", "timestamp")
        for row in reader:
            raw = row.get(ts_col, "") if ts_col else ""
            rows.append({"raw": raw, "dt": _norm_fyers_ts(raw)})
    return rows


# ---------------------------------------------------------------------------
# Engine key check
# ---------------------------------------------------------------------------

def _engine_key(fyers_dt: Optional[datetime]) -> Optional[str]:
    """
    Reproduce what the engine builds as the lookup key:
        target_candle_time.isoformat()
    where target_candle_time is an IST-aware datetime.

    The engine matches this key against c["date"] (the raw Fyers string).
    If they differ, the engine emits CANDLE_MISS and drops the bar silently.
    """
    if fyers_dt is None:
        return None
    return fyers_dt.isoformat()


# ---------------------------------------------------------------------------
# Report writers
# ---------------------------------------------------------------------------

def _write_tv_vs_fyers(
    tv_rows: list[dict],
    fyers_rows: list[dict],
    source_label: str,
    out_path: str,
) -> int:
    """Write TV vs Fyers comparison. Returns mismatch count."""
    mismatches = 0
    n_tv = len(tv_rows)
    n_fy = len(fyers_rows)
    n = max(n_tv, n_fy)

    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow([
            "bar_index",
            "timestamp_tv_raw", "timestamp_tv_ist",
            f"timestamp_{source_label}_raw", f"timestamp_{source_label}_ist",
            "match", "note",
        ])

        for i in range(n):
            tv  = tv_rows[i]  if i < n_tv else {"raw": "MISSING", "dt": None}
            fy  = fyers_rows[i] if i < n_fy else {"raw": "MISSING", "dt": None}

            tv_dt = tv["dt"]
            fy_dt = fy["dt"]

            if tv_dt is None and fy_dt is None:
                match = "BOTH_PARSE_FAIL"
                mismatches += 1
            elif tv_dt is None:
                match = "TV_PARSE_FAIL"
                mismatches += 1
            elif fy_dt is None:
                match = "FYERS_PARSE_FAIL"
                mismatches += 1
            elif tv_dt == fy_dt:
                match = "MATCH"
            else:
                diff_s = int((tv_dt - fy_dt).total_seconds())
                match  = f"MISMATCH ({diff_s:+d}s)"
                mismatches += 1

            writer.writerow([
                i,
                tv["raw"],  _to_ist_str(tv_dt),
                fy["raw"],  _to_ist_str(fy_dt),
                match,
                "bar counts differ" if i >= min(n_tv, n_fy) else "",
            ])

    return mismatches


def _write_ce_vs_pe(
    ce_rows: list[dict],
    pe_rows: list[dict],
    out_path: str,
) -> int:
    """CE vs PE alignment. Returns alignment failure count."""
    failures = 0
    n = max(len(ce_rows), len(pe_rows))

    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow([
            "bar_index",
            "timestamp_ce_raw", "timestamp_ce_ist",
            "timestamp_pe_raw", "timestamp_pe_ist",
            "aligned", "note",
        ])

        for i in range(n):
            ce = ce_rows[i] if i < len(ce_rows) else {"raw": "MISSING", "dt": None}
            pe = pe_rows[i] if i < len(pe_rows) else {"raw": "MISSING", "dt": None}

            ce_dt = ce["dt"]
            pe_dt = pe["dt"]

            if ce_dt is not None and pe_dt is not None and ce_dt == pe_dt:
                aligned = "YES"
            else:
                aligned = "NO"
                failures += 1

            writer.writerow([
                i,
                ce["raw"], _to_ist_str(ce_dt),
                pe["raw"], _to_ist_str(pe_dt),
                aligned,
                "CE bar count < PE" if i >= len(ce_rows) else
                "PE bar count < CE" if i >= len(pe_rows) else "",
            ])

    return failures


def _write_engine_key_report(
    fyers_rows: list[dict],
    source_label: str,
    out_path: str,
) -> int:
    """
    Show whether the Fyers raw date string matches engine isoformat key.

    The engine does: c["date"] == target_candle_time.isoformat()
    If fyers_raw != isoformat(fyers_dt), the engine will CANDLE_MISS.
    """
    mismatches = 0

    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow([
            "bar_index",
            "fyers_raw_date",
            "engine_isoformat_key",
            "exact_match",
            "note",
        ])

        for i, row in enumerate(fyers_rows):
            raw = row["raw"]
            dt  = row["dt"]
            key = _engine_key(dt) if dt else None

            exact_match = (raw == key)
            if not exact_match:
                mismatches += 1

            writer.writerow([
                i, raw, key or "PARSE_FAIL", "YES" if exact_match else "NO",
                "" if exact_match else
                "FORMAT MISMATCH — engine will emit CANDLE_MISS for this bar",
            ])

    return mismatches


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Timestamp parity audit: TV vs Fyers CE/PE vs engine key.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--tv",  metavar="FILE", required=True,
                   help="TradingView CSV export (requires 'time' or 'datetime' column).")
    p.add_argument("--ce",  metavar="FILE", required=True,
                   help="Fyers CE candle history CSV.")
    p.add_argument("--pe",  metavar="FILE", required=True,
                   help="Fyers PE candle history CSV.")
    p.add_argument("--out-prefix", metavar="PREFIX", default="ts_audit",
                   help="Prefix for output CSV files (default: ts_audit).")
    return p


def main() -> int:
    args = _build_parser().parse_args()

    print(f"[INFO] Loading TV:      {args.tv}")
    print(f"[INFO] Loading Fyers CE: {args.ce}")
    print(f"[INFO] Loading Fyers PE: {args.pe}")

    tv_rows = _load_tv(args.tv)
    ce_rows = _load_fyers(args.ce)
    pe_rows = _load_fyers(args.pe)

    print(f"[INFO] Bars — TV: {len(tv_rows)}  CE: {len(ce_rows)}  PE: {len(pe_rows)}")

    prefix = args.out_prefix
    tv_ce_path  = f"{prefix}_tv_vs_ce.csv"
    tv_pe_path  = f"{prefix}_tv_vs_pe.csv"
    ce_pe_path  = f"{prefix}_ce_vs_pe.csv"
    eng_ce_path = f"{prefix}_engine_key_ce.csv"

    tv_ce_mis  = _write_tv_vs_fyers(tv_rows, ce_rows, "fyers_ce", tv_ce_path)
    tv_pe_mis  = _write_tv_vs_fyers(tv_rows, pe_rows, "fyers_pe", tv_pe_path)
    ce_pe_fail = _write_ce_vs_pe(ce_rows, pe_rows, ce_pe_path)
    eng_mis    = _write_engine_key_report(ce_rows, "ce", eng_ce_path)

    print()
    print("=" * 60)
    print("  TIMESTAMP AUDIT SUMMARY")
    print("=" * 60)
    print(f"  TV vs Fyers-CE mismatches  : {tv_ce_mis:>4}  → {tv_ce_path}")
    print(f"  TV vs Fyers-PE mismatches  : {tv_pe_mis:>4}  → {tv_pe_path}")
    print(f"  CE vs PE alignment failures: {ce_pe_fail:>4}  → {ce_pe_path}")
    print(f"  Engine key format mismatches: {eng_mis:>3}  → {eng_ce_path}")
    print()
    if eng_mis:
        print("  !! ENGINE KEY FORMAT MISMATCH DETECTED !!")
        print("  The engine uses target_candle_time.isoformat() as the candle lookup key.")
        print("  If Fyers date strings don't match this format exactly, the engine will")
        print("  emit CANDLE_MISS and silently skip those bars — no indicators update.")
        print()
    total = tv_ce_mis + tv_pe_mis + ce_pe_fail + eng_mis
    verdict = "PASS — all timestamps aligned" if total == 0 else f"FAIL — {total} issues found"
    print(f"  VERDICT: {verdict}")
    print("=" * 60)

    return 1 if total > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
