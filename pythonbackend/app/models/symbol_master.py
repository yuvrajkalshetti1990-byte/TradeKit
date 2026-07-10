"""
Read-only Fyers symbol master loader.

Searches for the NSE F&O symbol master CSV in this order:
  1. $FYERS_SYMBOL_MASTER_NSE_FO_PATH  (env override)
  2. data/fyers_symbol_master/NSE_FO.csv
  3. data/NSE_FO.csv
  4. data/sm-extract/CompactScrip.csv   (development fallback)

CSV columns (CompactScrip.csv):
  exchange_token, trading_symbol, company_name, close_price, expiry,
  strike, tick_size, lot_size, instrument_name, option_type, segment,
  exchange, ...

The `trading_symbol` column does NOT carry the exchange prefix:
  row: NIFTY2660923450CE  → full symbol: NSE:NIFTY2660923450CE
  row: SENSEX26MAY82900CE → full symbol: BSE:SENSEX26MAY82900CE

instrument_name filter: "OPTIDX" covers NIFTY/BANKNIFTY; "IO" covers SENSEX.

This module is READ-ONLY. It does not modify any runtime state, strategy
state, DB, or broker state. Do not import from strategy_runner or adapters.
"""

from __future__ import annotations

import csv
import logging
import os
import threading
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_BASE_DIR = Path(__file__).resolve().parents[2]  # pythonbackend/

_SEARCH_PATHS: list[Path] = [
    _BASE_DIR / "data" / "fyers_symbol_master" / "NSE_FO.csv",
    _BASE_DIR / "data" / "NSE_FO.csv",
    _BASE_DIR / "data" / "sm-extract" / "CompactScrip.csv",
]

_OPTIDX_INSTRUMENTS: frozenset[str] = frozenset({"OPTIDX", "IO"})

# Module-level cache: dict keyed by trading_symbol (no exchange prefix)
_master_lock = threading.Lock()
_master_cache: dict[str, "_SymbolRow"] | None = None
_master_path_used: str | None = None
_master_load_error: str | None = None


@dataclass(frozen=True)
class _SymbolRow:
    trading_symbol: str   # without exchange prefix
    expiry: str           # as stored in CSV, e.g. "09-Jun-2026"
    strike: float
    tick_size: float
    lot_size: int
    instrument_name: str  # OPTIDX / IO
    option_type: str      # CE / PE
    exchange: str         # NFO / BFO
    company_name: str     # index root, e.g. "NIFTY" / "BANKNIFTY" / "SENSEX"


def _resolve_path() -> Path | None:
    env_path = os.environ.get("FYERS_SYMBOL_MASTER_NSE_FO_PATH")
    if env_path:
        p = Path(env_path)
        if p.is_file():
            return p
        logger.warning("SYMBOL_MASTER_ENV_PATH_NOT_FOUND | path=%s", env_path)

    for p in _SEARCH_PATHS:
        if p.is_file():
            return p
    return None


def _load_from_file(path: Path) -> dict[str, _SymbolRow]:
    rows: dict[str, _SymbolRow] = {}
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            instr = (row.get("instrument_name") or "").strip()
            if instr not in _OPTIDX_INSTRUMENTS:
                continue
            sym = (row.get("trading_symbol") or "").strip()
            if not sym:
                continue
            try:
                rows[sym] = _SymbolRow(
                    trading_symbol=sym,
                    expiry=(row.get("expiry") or "").strip(),
                    strike=float(row.get("strike") or 0),
                    tick_size=float(row.get("tick_size") or 0),
                    lot_size=int(float(row.get("lot_size") or 0)),
                    instrument_name=instr,
                    option_type=(row.get("option_type") or "").strip(),
                    exchange=(row.get("exchange") or "").strip(),
                    company_name=(row.get("company_name") or "").strip(),
                )
            except (ValueError, KeyError):
                continue
    return rows


def ensure_loaded() -> tuple[bool, str | None]:
    """Load symbol master into module cache if not already loaded.

    Returns (ok: bool, error: str | None).
    Thread-safe; subsequent calls are no-ops after first load.
    """
    global _master_cache, _master_path_used, _master_load_error
    with _master_lock:
        if _master_cache is not None:
            return True, None
        if _master_load_error is not None:
            return False, _master_load_error

        path = _resolve_path()
        if path is None:
            _master_load_error = "SYMBOL_MASTER_FILE_NOT_FOUND"
            return False, _master_load_error

        try:
            _master_cache = _load_from_file(path)
            _master_path_used = str(path)
            logger.info(
                "SYMBOL_MASTER_LOADED | path=%s | rows=%d", path, len(_master_cache)
            )
            return True, None
        except Exception as exc:
            _master_load_error = f"SYMBOL_MASTER_LOAD_ERROR: {exc}"
            logger.error("SYMBOL_MASTER_LOAD_ERROR | path=%s | err=%s", path, exc)
            return False, _master_load_error


def reload() -> tuple[bool, str | None]:
    """Force a re-load of the master from disk. Used after an in-process refresh
    (symbol_master_autorefresh) atomically replaced the active CompactScrip.csv —
    clears the cache AND the sticky load error, then loads fresh. Thread-safe.
    Removes the old 'backend restart required' constraint for master replacement."""
    global _master_cache, _master_path_used, _master_load_error
    with _master_lock:
        _master_cache = None
        _master_path_used = None
        _master_load_error = None
    return ensure_loaded()


def lookup(trading_symbol_no_prefix: str) -> _SymbolRow | None:
    """Look up a symbol by trading_symbol (without exchange prefix).

    Returns None if not found or master not loaded.
    Does NOT trigger loading — call ensure_loaded() first.
    """
    if _master_cache is None:
        return None
    return _master_cache.get(trading_symbol_no_prefix)


def master_info() -> dict[str, Any]:
    """Return a summary dict for use in health/readiness endpoints."""
    with _master_lock:
        loaded = _master_cache is not None
        return {
            "loaded": loaded,
            "rowCount": len(_master_cache) if loaded else 0,
            "pathUsed": _master_path_used,
            "loadError": _master_load_error,
        }


def find_master_file() -> tuple[bool, str | None]:
    """Check whether the master file exists on disk (no parsing). O(1)."""
    env_path = os.environ.get("FYERS_SYMBOL_MASTER_NSE_FO_PATH")
    if env_path and Path(env_path).is_file():
        return True, env_path
    for p in _SEARCH_PATHS:
        if p.is_file():
            return True, str(p)
    return False, None


# Columns the parser (_load_from_file) depends on. Used by the read-only
# health endpoint to verify the CSV shape without re-parsing.
REQUIRED_COLUMNS: tuple[str, ...] = (
    "trading_symbol",
    "company_name",
    "expiry",
    "strike",
    "tick_size",
    "lot_size",
    "instrument_name",
    "option_type",
    "exchange",
)


def resolved_path() -> Path | None:
    """Public read-only accessor for the resolved master file path (or None)."""
    return _resolve_path()


def header_columns() -> list[str]:
    """Read ONLY the CSV header row from disk (no full parse, no cache).

    Returns [] if the file is missing or unreadable. Read-only.
    """
    path = _resolve_path()
    if path is None:
        return []
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            return next(csv.reader(fh), [])
    except Exception:  # noqa: BLE001 — health endpoint must never raise
        return []


def raw_data_row_count() -> int:
    """Count CSV data rows on disk (excludes header). -1 if file missing/unreadable.

    Disk read — independent of the module cache. Used for file-health row count.
    """
    path = _resolve_path()
    if path is None:
        return -1
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            n = sum(1 for _ in fh)
        return max(n - 1, 0)  # minus header
    except Exception:  # noqa: BLE001
        return -1


def index_option_rows(index_root: str) -> list[tuple["date | None", float, str]]:
    """Read-only: (expiry_date, strike, option_type) tuples for an index.

    Matched case-insensitively against the CSV company_name column. Uses the
    module cache — call ensure_loaded() first. Returns [] if not loaded.
    Does NOT trigger loading and does NOT mutate anything.
    """
    if _master_cache is None:
        return []
    root = (index_root or "").strip().upper()
    out: list[tuple[date | None, float, str]] = []
    for row in _master_cache.values():
        if (row.company_name or "").strip().upper() != root:
            continue
        out.append((parse_expiry(row.expiry), row.strike, (row.option_type or "").strip().upper()))
    return out


def parse_expiry(expiry_str: str) -> date | None:
    """Parse a CSV expiry string ("09-Jun-2026") into a date. Returns None on failure."""
    s = (expiry_str or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s, "%d-%b-%Y").date()
    except ValueError:
        return None


def list_expiry_dates(index_root: str) -> list[date]:
    """Return sorted distinct option expiry dates for an index (by company_name).

    `index_root` is matched case-insensitively against the CSV company_name
    column (e.g. "NIFTY", "BANKNIFTY", "SENSEX"). This avoids the FINNIFTY /
    MIDCPNIFTY / NIFTYNXT50 ambiguity that trading-symbol prefix matching has.

    Read-only. Returns [] if master not loaded or no matching rows found.
    Does NOT trigger loading — call ensure_loaded() first.
    """
    if _master_cache is None:
        return []
    root = (index_root or "").strip().upper()
    seen: set[date] = set()
    for row in _master_cache.values():
        if (row.company_name or "").strip().upper() != root:
            continue
        d = parse_expiry(row.expiry)
        if d is not None:
            seen.add(d)
    return sorted(seen)
