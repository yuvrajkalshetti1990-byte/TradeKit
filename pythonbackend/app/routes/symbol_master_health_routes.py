"""
Read-only Symbol Master freshness + coverage health endpoint (SM1).

  GET /api/v1/broker/symbol-master/health?index=NIFTY
      index = NIFTY | BANKNIFTY | SENSEX | ALL (default ALL)

Tells operators whether the committed CompactScrip.csv is fresh and usable for
auto-strike / expiry resolution. VISIBILITY ONLY — it never:
  - refreshes / downloads / replaces the CSV
  - mutates the module cache or triggers a reload
  - touches config, StrategyRunner, WS, DB, broker, or the frontend

File metadata (presence, size, mtime, age, raw row count, header columns) is
read fresh from disk each call. Parsed coverage (expiries, strike ranges,
CE/PE completeness) reuses the existing symbol_master module cache — SM1 adds
no cache-reload support (that is SM2).

The committed source is the HDFC Sky "Compact" download, NOT a proven Fyers
official symbol master, so `source` is reported as HDFC_COMPACT / UNKNOWN_COMPACT
with a standing SOURCE_NOT_FYERS warning. We do not pretend otherwise.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter

import app.models.symbol_master as sm
# Reuse the resolver's weekly/monthly classification + IST "today" so coverage
# health never drifts from what /auto-strikes/preview actually resolves.
from app.routes.auto_strike_routes import _classify_expiries, _ist_today

router = APIRouter(tags=["symbol-master-health"])

_SUPPORTED_INDICES: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "SENSEX")

# Thresholds (visibility only — nothing is ever blocked in SM1).
_STALE_AGE_HOURS = 48.0
_ROW_COUNT_INVALID_BELOW = 100      # below this the file is structurally broken
_ROW_COUNT_LOW_WARN_BELOW = 5000    # below this warn LOW_ROW_COUNT
_STRIKE_RANGE_MIN_WARN = 20         # current-weekly strike count below this warns

# Indices that structurally have NO weekly expiries (FYERS-confirmed, SM2A/SM2B).
# For these, absence of current/next weekly is expected — NOT INSUFFICIENT_COVERAGE.
_MONTHLY_ONLY_INDICES = {"BANKNIFTY"}

# Status precedence (worst wins) for the top-level rollup.
_STATUS_RANK = {
    "MISSING": 5,
    "INVALID": 4,
    "INSUFFICIENT_COVERAGE": 3,
    "STALE": 2,
    "OK": 1,
}


def _worst(*statuses: str) -> str:
    best = "OK"
    for s in statuses:
        if _STATUS_RANK.get(s, 0) > _STATUS_RANK.get(best, 0):
            best = s
    return best


def _read_sidecar_meta(path_str: str | None) -> dict[str, Any] | None:
    """Read CompactScrip.meta.json sitting beside the active file, if present.

    Read-only; the parser does not need this file. Written by SM2B on replace.
    """
    if not path_str:
        return None
    meta_path = Path(path_str).with_name("CompactScrip.meta.json")
    if not meta_path.is_file():
        return None
    try:
        with open(meta_path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001 — health endpoint never raises
        return None


def _source_label(path_str: str | None, meta: dict[str, Any] | None) -> str:
    # Prefer the sidecar metadata source (set by SM2B on FYERS replace).
    if meta and isinstance(meta.get("source"), str) and meta["source"].strip():
        return meta["source"].strip().upper()
    if path_str and path_str.replace("\\", "/").endswith("sm-extract/CompactScrip.csv"):
        return "HDFC_COMPACT"
    return "UNKNOWN_COMPACT"


def _build_file_health() -> dict[str, Any]:
    """Disk-read file metadata + column check. Never raises."""
    present, path_str = sm.find_master_file()
    warnings: list[str] = []

    if not present or not path_str:
        return {
            "present": False,
            "filePath": None,
            "sizeBytes": None,
            "modifiedAt": None,
            "ageHours": None,
            "rowCount": None,
            "requiredColumnsPresent": False,
            "missingColumns": list(sm.REQUIRED_COLUMNS),
            "source": "UNKNOWN_COMPACT",
            "status": "MISSING",
            "warnings": ["SOURCE_NOT_FYERS"],  # unknown/missing source is not proven Fyers
        }, "MISSING"

    size_bytes: int | None = None
    modified_at: str | None = None
    age_hours: float | None = None
    try:
        st = os.stat(path_str)
        size_bytes = st.st_size
        mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
        modified_at = mtime.isoformat()
        age_hours = round((datetime.now(timezone.utc) - mtime).total_seconds() / 3600.0, 1)
    except OSError:
        pass

    header = sm.header_columns()
    missing_cols = [c for c in sm.REQUIRED_COLUMNS if c not in header]
    required_cols_present = not missing_cols

    raw_rows = sm.raw_data_row_count()
    row_count = raw_rows if raw_rows >= 0 else None

    meta = _read_sidecar_meta(path_str)
    source = _source_label(path_str, meta)

    # ── File-level status ──────────────────────────────────────────────
    if source != "FYERS":
        warnings.append("SOURCE_NOT_FYERS")
    if not required_cols_present:
        warnings.append("MISSING_REQUIRED_COLUMNS")
    if row_count is not None and 0 <= row_count < _ROW_COUNT_LOW_WARN_BELOW:
        warnings.append("LOW_ROW_COUNT")
    if age_hours is not None and age_hours > _STALE_AGE_HOURS:
        warnings.append("STALE_FILE")

    if not required_cols_present or (row_count is not None and row_count < _ROW_COUNT_INVALID_BELOW):
        status = "INVALID"
    elif age_hours is not None and age_hours > _STALE_AGE_HOURS:
        status = "STALE"
    else:
        status = "OK"

    return {
        "present": True,
        "filePath": path_str,
        "sizeBytes": size_bytes,
        "modifiedAt": modified_at,
        "ageHours": age_hours,
        "rowCount": row_count,
        "requiredColumnsPresent": required_cols_present,
        "missingColumns": missing_cols,
        "source": source,
        "sourceMeta": meta,  # sidecar CompactScrip.meta.json (FYERS replace), or null
        "status": status,
        # mtime reflects the file's last WRITE time (= git checkout time on a
        # deployed server), NOT the data snapshot date. Coverage is the
        # authoritative freshness signal — see index blocks.
        "ageHoursNote": "ageHours = file mtime age (checkout time on server), not data snapshot age",
        "status_note": "file-level status; see per-index status for coverage",
        "warnings": warnings,
    }, status


def _strike_range_block(
    rows: list[tuple[Any, float, str]], expiry_iso: str, type_label: str
) -> dict[str, Any]:
    """Build a strike-range/CE-PE block for one expiry from (date, strike, opt) rows."""
    ce_strikes: set[float] = set()
    pe_strikes: set[float] = set()
    all_strikes: set[float] = set()
    for _d, strike, opt in rows:
        all_strikes.add(strike)
        if opt == "CE":
            ce_strikes.add(strike)
        elif opt == "PE":
            pe_strikes.add(strike)
    ce_pe_complete = bool(all_strikes) and (ce_strikes == pe_strikes)
    return {
        "expiry": expiry_iso,
        "type": type_label,
        "minStrike": int(min(all_strikes)) if all_strikes else None,
        "maxStrike": int(max(all_strikes)) if all_strikes else None,
        "strikeCount": len(all_strikes),
        "ceCount": len(ce_strikes),
        "peCount": len(pe_strikes),
        "cePeComplete": ce_pe_complete,
    }


def _build_index_coverage(index: str, master_ok: bool, file_status: str) -> dict[str, Any]:
    idx = index.upper()
    warnings: list[str] = []

    if not master_ok:
        # File missing/invalid — coverage cannot be parsed; mirror file status.
        return {
            "index": idx,
            "rowCount": 0,
            "currentWeekly": None,
            "nextWeekly": None,
            "monthly": None,
            "latestExpiry": None,
            "futureWeeklies": [],
            "futureMonthlies": [],
            "strikeRanges": [],
            "status": "MISSING" if file_status == "MISSING" else "INVALID",
            "warnings": warnings,
        }

    rows = sm.index_option_rows(idx)  # [(date|None, strike, opt), ...]
    row_count = len(rows)
    if row_count == 0:
        warnings.append("INDEX_NOT_FOUND")
        return {
            "index": idx,
            "rowCount": 0,
            "currentWeekly": None,
            "nextWeekly": None,
            "monthly": None,
            "latestExpiry": None,
            "futureWeeklies": [],
            "futureMonthlies": [],
            "strikeRanges": [],
            "status": "INSUFFICIENT_COVERAGE",
            "warnings": warnings,
        }

    today = _ist_today()
    all_dates = sorted({d for (d, _s, _o) in rows if d is not None})
    weeklies_all, monthlies_all = _classify_expiries(all_dates)

    future_weeklies = sorted(d for d in weeklies_all if d >= today)
    future_monthlies = sorted(d for d in monthlies_all if d >= today)

    current_weekly = future_weeklies[0] if future_weeklies else None
    next_weekly = future_weeklies[1] if len(future_weeklies) > 1 else None
    current_month_monthly = next(
        (d for d in future_monthlies if d.year == today.year and d.month == today.month), None
    )
    monthly = current_month_monthly or (future_monthlies[0] if future_monthlies else None)
    latest_expiry = max(all_dates) if all_dates else None

    monthly_only = idx in _MONTHLY_ONLY_INDICES
    if monthly_only:
        # Weeklies don't exist for this index by design — not a coverage gap.
        warnings.append("MONTHLY_ONLY_INDEX")
    else:
        if current_weekly is None:
            warnings.append("NO_CURRENT_WEEKLY")
        if next_weekly is None:
            warnings.append("NO_NEXT_WEEKLY")
    if monthly is None:
        warnings.append("NO_MONTHLY")
    if not future_weeklies and not future_monthlies:
        warnings.append("NO_FUTURE_EXPIRY")

    # Strike-range / CE-PE completeness for the key resolved expiries.
    strike_ranges: list[dict[str, Any]] = []
    for d, type_label in (
        (current_weekly, "CURRENT_WEEKLY"),
        (next_weekly, "NEXT_WEEKLY"),
        (monthly, "MONTHLY"),
    ):
        if d is None:
            continue
        exp_rows = [(rd, s, o) for (rd, s, o) in rows if rd == d]
        block = _strike_range_block(exp_rows, d.isoformat(), type_label)
        strike_ranges.append(block)
        if not block["cePeComplete"]:
            if "CE_PE_PAIR_MISMATCH" not in warnings:
                warnings.append("CE_PE_PAIR_MISMATCH")
        if type_label == "CURRENT_WEEKLY" and block["strikeCount"] < _STRIKE_RANGE_MIN_WARN:
            warnings.append("INSUFFICIENT_STRIKE_RANGE")

    # Per-index status. Monthly-only indices (BANKNIFTY) need only monthly;
    # weekly-bearing indices need current+next weekly + monthly.
    if monthly_only:
        insufficient = monthly is None
    else:
        insufficient = current_weekly is None or next_weekly is None or monthly is None
    if insufficient:
        status = "INSUFFICIENT_COVERAGE"
    elif file_status == "STALE":
        status = "STALE"
    else:
        status = "OK"

    return {
        "index": idx,
        "rowCount": row_count,
        "currentWeekly": current_weekly.isoformat() if current_weekly else None,
        "nextWeekly": next_weekly.isoformat() if next_weekly else None,
        "monthly": monthly.isoformat() if monthly else None,
        "latestExpiry": latest_expiry.isoformat() if latest_expiry else None,
        "futureWeeklies": [d.isoformat() for d in future_weeklies],
        "futureMonthlies": [d.isoformat() for d in future_monthlies],
        "strikeRanges": strike_ranges,
        "status": status,
        "warnings": warnings,
    }


@router.get("/api/v1/broker/symbol-master/health")
async def symbol_master_health(index: str = "ALL") -> dict[str, Any]:
    requested = (index or "ALL").strip().upper()
    if requested == "ALL":
        indices = list(_SUPPORTED_INDICES)
    elif requested in _SUPPORTED_INDICES:
        indices = [requested]
    else:
        return {
            "status": "error",
            "errorCode": "UNSUPPORTED_INDEX",
            "message": f"Unsupported index: {index}",
            "supported": list(_SUPPORTED_INDICES) + ["ALL"],
        }

    file_health, file_status = _build_file_health()

    # Parsed coverage uses the module cache (MODULE_CACHE). ensure_loaded() reads
    # disk only on first call this process; SM1 adds NO reload.
    master_ok = False
    if file_health["present"] and file_status != "INVALID":
        master_ok, _ = sm.ensure_loaded()

    coverage = [_build_index_coverage(i, master_ok, file_status) for i in indices]

    overall = _worst(file_status, *[c["status"] for c in coverage])

    return {
        "status": "success",
        "data": {
            "overallStatus": overall,
            "cacheBehavior": "DISK_READ (file metadata + header) + MODULE_CACHE (parsed coverage)",
            "reloadSupportAdded": False,
            "fileHealth": file_health,
            "coverage": coverage,
            "thresholds": {
                "staleAgeHours": _STALE_AGE_HOURS,
                "rowCountInvalidBelow": _ROW_COUNT_INVALID_BELOW,
                "rowCountLowWarnBelow": _ROW_COUNT_LOW_WARN_BELOW,
                "currentWeeklyStrikeCountWarnBelow": _STRIKE_RANGE_MIN_WARN,
            },
        },
    }
