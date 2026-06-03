"""
FYERS public Symbol Master → CompactScrip-compatible transform + validation.

READ-ONLY / GENERATE-ONLY helper module (SM2A). Used by
scripts/refresh_fyers_symbol_master.py. This module:
  - downloads the FYERS public NSE_FO / BSE_FO symbol master CSVs
  - transforms index-option rows into the CompactScrip schema that
    app/models/symbol_master.py already parses
  - validates coverage / CE-PE completeness / auto-strike compatibility

It NEVER writes the active data/sm-extract/CompactScrip.csv, never mutates the
symbol_master module cache, and never touches engine/config/DB/WS/broker.

FYERS public CSV is headerless. Verified column layout (0-based), e.g.:
  NSE:  ...,NIFTY 09 Jun 26 18800 CE,14,65,0.05,,...,1780999200,NSE:NIFTY2660918800CE,10,11,41934,NIFTY,26000,18800.0,CE,...
  idx 0  = fytoken (exchange_token)
  idx 1  = description
  idx 2  = exchange-instrument-type  (14 = INDEX option; 15 = stock option; 11/13 = futures)
  idx 3  = lot size
  idx 4  = tick size
  idx 8  = expiry epoch (seconds)
  idx 9  = full ticker incl exchange prefix (e.g. NSE:NIFTY2660918800CE)
  idx 11 = segment
  idx 13 = underlying / company name (NIFTY / BANKNIFTY / SENSEX / ...)
  idx 15 = strike (-1.0 for futures)
  idx 16 = option type (CE / PE / XX)
"""

from __future__ import annotations

import csv
import io
import urllib.request
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

FYERS_URLS: dict[str, str] = {
    "NSE_FO": "https://public.fyers.in/sym_details/NSE_FO.csv",
    "BSE_FO": "https://public.fyers.in/sym_details/BSE_FO.csv",
}

# Per-source mapping into the CompactScrip schema the existing parser expects.
#   instrument_name: OPTIDX (NSE index opts) / IO (BSE index opts) — matches HDFC file.
#   exchange:        NFO / BFO — matches HDFC file.
_SOURCE_MAP: dict[str, dict[str, str]] = {
    "NSE_FO": {"instrument_name": "OPTIDX", "exchange": "NFO"},
    "BSE_FO": {"instrument_name": "IO", "exchange": "BFO"},
}

# Index-option discriminator in the FYERS file (column index 2).
_INDEX_OPTION_INSTR_TYPE = "14"

_IST = ZoneInfo("Asia/Kolkata")

# Target CompactScrip header — identical order to the committed HDFC file so the
# generated file is a drop-in for symbol_master.py's DictReader.
TARGET_HEADER: list[str] = [
    "exchange_token", "trading_symbol", "company_name", "close_price", "expiry",
    "strike", "tick_size", "lot_size", "instrument_name", "option_type",
    "segment", "exchange", "fin_instrm_pdct_tp_cd", "asset_code",
    "settlement_type", "isin",
]

# Columns the symbol_master parser + SM1 health endpoint require.
REQUIRED_COLUMNS: tuple[str, ...] = (
    "trading_symbol", "company_name", "expiry", "strike", "tick_size",
    "lot_size", "instrument_name", "option_type", "exchange",
)

TARGET_INDICES: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "SENSEX")


class TransformError(Exception):
    """Carries a machine-readable error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# ──────────────────────────────────────────────────────────────────────────────
# Download
# ──────────────────────────────────────────────────────────────────────────────

def download_fyers_csv(source_key: str, timeout: int = 60) -> str:
    """Download a FYERS public symbol master CSV. Raises TransformError on failure."""
    url = FYERS_URLS[source_key]
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "tradekit-sm-refresh/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (trusted host)
            if resp.status != 200:
                raise TransformError("FYERS_DOWNLOAD_FAILED", f"{url} → HTTP {resp.status}")
            text = resp.read().decode("utf-8", errors="replace")
    except TransformError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise TransformError("FYERS_DOWNLOAD_FAILED", f"{url} → {exc}") from exc

    if not text or not text.strip():
        raise TransformError("FYERS_CSV_EMPTY", f"{url} returned empty body")
    return text


# ──────────────────────────────────────────────────────────────────────────────
# Transform
# ──────────────────────────────────────────────────────────────────────────────

def _epoch_to_expiry(epoch_str: str) -> str | None:
    """FYERS expiry epoch (seconds) → 'DD-Mon-YYYY' in IST. None on parse failure."""
    try:
        e = float(epoch_str)
    except (TypeError, ValueError):
        return None
    try:
        return datetime.fromtimestamp(e, _IST).strftime("%d-%b-%Y")
    except (OverflowError, OSError, ValueError):
        return None


def transform_source(text: str, source_key: str) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Transform one FYERS CSV into target-schema index-option rows.

    Returns (rows, stats). Skips non-index-option rows (futures, stock options).
    """
    mapping = _SOURCE_MAP[source_key]
    rows: list[dict[str, str]] = []
    total = 0
    index_opt = 0
    skipped_bad = 0

    reader = csv.reader(io.StringIO(text))
    for parts in reader:
        total += 1
        if len(parts) < 17:
            continue
        if parts[2].strip() != _INDEX_OPTION_INSTR_TYPE:
            continue  # not an index option
        opt_type = parts[16].strip().upper()
        if opt_type not in ("CE", "PE"):
            continue
        index_opt += 1

        full_sym = parts[9].strip()
        trading_symbol = full_sym.split(":", 1)[1] if ":" in full_sym else full_sym
        expiry = _epoch_to_expiry(parts[8].strip())
        if not trading_symbol or expiry is None:
            skipped_bad += 1
            continue
        try:
            strike = float(parts[15])
            tick = float(parts[4])
            lot = int(float(parts[3]))
        except (ValueError, IndexError):
            skipped_bad += 1
            continue

        rows.append({
            "exchange_token": parts[0].strip(),
            "trading_symbol": trading_symbol,
            "company_name": parts[13].strip(),
            "close_price": "0",
            "expiry": expiry,
            "strike": f"{strike:.4f}",
            "tick_size": f"{tick:.4f}",
            "lot_size": str(lot),
            "instrument_name": mapping["instrument_name"],
            "option_type": opt_type,
            "segment": parts[11].strip(),
            "exchange": mapping["exchange"],
            "fin_instrm_pdct_tp_cd": "",
            "asset_code": "",
            "settlement_type": "",
            "isin": "",
        })

    stats = {
        "source": source_key,
        "totalLines": total,
        "indexOptionRows": index_opt,
        "skippedBad": skipped_bad,
        "emitted": len(rows),
    }
    return rows, stats


def write_compact_csv(rows: list[dict[str, str]], out_path: str) -> None:
    """Write rows to a CompactScrip-format CSV at out_path (generated/temp only)."""
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=TARGET_HEADER)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)


def parse_compact_rows(path: str) -> list[dict[str, str]]:
    """Read a CompactScrip-format CSV into row dicts (OPTIDX/IO only). Read-only.

    Mirrors symbol_master._load_from_file's instrument filter. Used to load the
    active HDFC file for comparison WITHOUT touching the module cache.
    """
    out: list[dict[str, str]] = []
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            instr = (row.get("instrument_name") or "").strip()
            if instr not in ("OPTIDX", "IO"):
                continue
            out.append(row)
    return out


# ──────────────────────────────────────────────────────────────────────────────
# Coverage / validation (operate on in-memory rows — never the live cache)
# ──────────────────────────────────────────────────────────────────────────────

def _row_expiry_date(row: dict[str, str]):
    from app.models.symbol_master import parse_expiry
    return parse_expiry(row.get("expiry", ""))


def coverage_for_index(rows: list[dict[str, str]], index: str) -> dict[str, Any]:
    """Compute expiry/strike coverage for one index from row dicts.

    Reuses the resolver's weekly/monthly classification + IST today so this can't
    drift from /auto-strikes/preview.
    """
    from app.routes.auto_strike_routes import _classify_expiries, _ist_today

    idx = index.upper()
    idx_rows = [r for r in rows if (r.get("company_name") or "").strip().upper() == idx]
    warnings: list[str] = []
    if not idx_rows:
        return {"index": idx, "rowCount": 0, "currentWeekly": None, "nextWeekly": None,
                "monthly": None, "latestExpiry": None, "futureWeeklies": [],
                "futureMonthlies": [], "strikeRanges": [], "warnings": ["INDEX_NOT_FOUND"]}

    parsed = [(_row_expiry_date(r), r) for r in idx_rows]
    all_dates = sorted({d for (d, _r) in parsed if d is not None})
    today = _ist_today()
    weeklies_all, monthlies_all = _classify_expiries(all_dates)
    future_weeklies = sorted(d for d in weeklies_all if d >= today)
    future_monthlies = sorted(d for d in monthlies_all if d >= today)

    current_weekly = future_weeklies[0] if future_weeklies else None
    next_weekly = future_weeklies[1] if len(future_weeklies) > 1 else None
    current_month_monthly = next(
        (d for d in future_monthlies if d.year == today.year and d.month == today.month), None)
    monthly = current_month_monthly or (future_monthlies[0] if future_monthlies else None)
    latest_expiry = max(all_dates) if all_dates else None

    if current_weekly is None:
        warnings.append("NO_CURRENT_WEEKLY")
    if next_weekly is None:
        warnings.append("NO_NEXT_WEEKLY")
    if monthly is None:
        warnings.append("NO_MONTHLY")

    strike_ranges: list[dict[str, Any]] = []
    for d, label in ((current_weekly, "CURRENT_WEEKLY"), (next_weekly, "NEXT_WEEKLY"),
                     (monthly, "MONTHLY")):
        if d is None:
            continue
        ce: set[float] = set()
        pe: set[float] = set()
        alls: set[float] = set()
        for ed, r in parsed:
            if ed != d:
                continue
            try:
                s = float(r.get("strike") or 0)
            except ValueError:
                continue
            alls.add(s)
            if (r.get("option_type") or "").strip().upper() == "CE":
                ce.add(s)
            elif (r.get("option_type") or "").strip().upper() == "PE":
                pe.add(s)
        complete = bool(alls) and ce == pe
        if not complete:
            warnings.append("CE_PE_PAIR_MISMATCH")
        strike_ranges.append({
            "expiry": d.isoformat(), "type": label,
            "minStrike": int(min(alls)) if alls else None,
            "maxStrike": int(max(alls)) if alls else None,
            "strikeCount": len(alls), "ceCount": len(ce), "peCount": len(pe),
            "cePeComplete": complete,
        })

    return {
        "index": idx,
        "rowCount": len(idx_rows),
        "currentWeekly": current_weekly.isoformat() if current_weekly else None,
        "nextWeekly": next_weekly.isoformat() if next_weekly else None,
        "monthly": monthly.isoformat() if monthly else None,
        "latestExpiry": latest_expiry.isoformat() if latest_expiry else None,
        "futureWeeklies": [d.isoformat() for d in future_weeklies],
        "futureMonthlies": [d.isoformat() for d in future_monthlies],
        "strikeRanges": strike_ranges,
        "warnings": sorted(set(warnings)),
    }


def auto_strike_check(rows: list[dict[str, str]], index: str, ref_price: float) -> dict[str, Any]:
    """Resolve ATM/S1-S5 for ref_price against currentWeekly and check all 10 CE/PE
    symbols exist in the generated rows. Pure — uses resolver math + build_fyers_symbol.
    """
    from app.routes.auto_strike_routes import (
        _classify_expiries, _ist_today, _ladder_offsets, _nearest_step_half_up)
    from app.strategy.data_engine import build_fyers_symbol

    idx = index.upper()
    idx_rows = [r for r in rows if (r.get("company_name") or "").strip().upper() == idx]
    symbol_set = {r["trading_symbol"] for r in idx_rows}

    dates = sorted({_row_expiry_date(r) for r in idx_rows if _row_expiry_date(r) is not None})
    today = _ist_today()
    weeklies_all, _ = _classify_expiries(dates)
    future_weeklies = sorted(d for d in weeklies_all if d >= today)
    if not future_weeklies:
        return {"index": idx, "ref": ref_price, "status": "NO_CURRENT_WEEKLY",
                "atm": None, "strikes": [], "missing": []}

    expiry = future_weeklies[0]
    atm = _nearest_step_half_up(ref_price, 50)
    strikes = [atm + o for o in _ladder_offsets(atm)]
    missing: list[str] = []
    resolved: list[dict[str, Any]] = []
    for label, role, strike in zip(["S1", "S2", "S3", "S4", "S5"],
                                   ["ITM2", "ITM1", "ATM", "OTM1", "OTM2"], strikes):
        ce = build_fyers_symbol(idx, strike, "CE", expiry.year % 100, expiry.month, expiry.day)
        pe = build_fyers_symbol(idx, strike, "PE", expiry.year % 100, expiry.month, expiry.day)
        ce_key = ce.split(":", 1)[1] if ":" in ce else ce
        pe_key = pe.split(":", 1)[1] if ":" in pe else pe
        ce_found = ce_key in symbol_set
        pe_found = pe_key in symbol_set
        if not ce_found:
            missing.append(ce)
        if not pe_found:
            missing.append(pe)
        resolved.append({"label": label, "role": role, "strike": strike,
                         "ceFound": ce_found, "peFound": pe_found})

    return {
        "index": idx, "ref": ref_price, "expiry": expiry.isoformat(),
        "atm": atm, "strikes": resolved, "missing": missing,
        "status": "PASS" if not missing else "AUTO_STRIKE_SYMBOLS_MISSING",
    }
