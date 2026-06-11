"""
LIVE-2 — Zerodha instrument master loader + read-only resolver.

Resolves a broker-neutral CanonicalInstrument (BA-2) to Zerodha's executable
identity (tradingsymbol + instrument_token + lot/tick) using a LOCAL Zerodha
instruments dump. NOTHING here places, cancels, modifies, or queries any live
order, position, or trade API. No Zerodha SDK is imported. No network call is made.

Master file (default): pythonbackend/data/zerodha/instruments.csv
This is the standard Kite "instruments" dump (one row per instrument). Expected
columns (extra columns ignored, missing optional columns tolerated):
    instrument_token, exchange_token, tradingsymbol, name, expiry, strike,
    tick_size, lot_size, instrument_type, segment, exchange

Errors are raised as ZerodhaResolutionError with a machine-readable `.code`:
    ZERODHA_INSTRUMENT_MASTER_MISSING
    ZERODHA_INSTRUMENT_MASTER_PARSE_ERROR
    ZERODHA_INSTRUMENT_NOT_FOUND
    ZERODHA_INSTRUMENT_AMBIGUOUS
A fake/guessed symbol is NEVER returned.
"""

from __future__ import annotations

import csv
import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from app.config import DATA_DIR
from app.adapters.instruments import Broker, BrokerInstrumentRef, CanonicalInstrument

logger = logging.getLogger(__name__)

DEFAULT_MASTER_PATH = DATA_DIR / "zerodha" / "instruments.csv"

# Error codes
ZERODHA_INSTRUMENT_MASTER_MISSING = "ZERODHA_INSTRUMENT_MASTER_MISSING"
ZERODHA_INSTRUMENT_MASTER_PARSE_ERROR = "ZERODHA_INSTRUMENT_MASTER_PARSE_ERROR"
ZERODHA_INSTRUMENT_NOT_FOUND = "ZERODHA_INSTRUMENT_NOT_FOUND"
ZERODHA_INSTRUMENT_AMBIGUOUS = "ZERODHA_INSTRUMENT_AMBIGUOUS"

# Canonical exchange (NSE/BSE) → Zerodha F&O option exchange code.
_FNO_EXCHANGE = {"NSE": "NFO", "BSE": "BFO"}

# Current expected NIFTY F&O lot size (post-revision). Used ONLY as a read-only
# readiness/sanity signal — NEVER as execution logic. If a master resolves NIFTY
# options to a different lot size, readiness surfaces a non-blocking warning so a
# stale master (e.g. old 75) does not pass silently.
EXPECTED_NIFTY_LOT_SIZE = 65

# Zerodha instruments dump is regenerated once daily. A file older than this
# threshold is considered stale for LIVE-6B preflight purposes.
STALE_THRESHOLD_HOURS: float = 25.0
ZERODHA_NIFTY_LOT_SIZE_UNEXPECTED = "ZERODHA_NIFTY_LOT_SIZE_UNEXPECTED"

# Current expected BANKNIFTY F&O lot size (per Zerodha reference). Same read-only
# readiness/sanity role as the NIFTY guard above — flags a stale master (e.g. old
# 35) with a NON-BLOCKING warning; never used as execution logic, never blocks
# readiness or LIVE gating. Only probed when the master actually carries BANKNIFTY
# options (a NIFTY-only master is unaffected).
EXPECTED_BANKNIFTY_LOT_SIZE = 30
ZERODHA_BANKNIFTY_LOT_SIZE_UNEXPECTED = "ZERODHA_BANKNIFTY_LOT_SIZE_UNEXPECTED"


class ZerodhaResolutionError(Exception):
    """Carries a machine-readable `.code` for clear, testable failures."""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or code)


# ── master cache (keyed by path + mtime so an updated file reloads) ──────────
_cache: dict[str, Any] = {"key": None, "rows": None}


def _resolve_path(path: str | Path | None) -> Path:
    return Path(path) if path is not None else DEFAULT_MASTER_PATH


def find_master(path: str | Path | None = None) -> tuple[bool, str]:
    p = _resolve_path(path)
    return p.exists(), str(p)


def _parse_strike(val: str) -> float | None:
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_expiry(val: str) -> date | None:
    if not val:
        return None
    val = val.strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d-%b-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(val, fmt).date()
        except ValueError:
            continue
    # ISO fallback (handles e.g. "2026-06-09" already covered, but datetimes too)
    try:
        return date.fromisoformat(val[:10])
    except ValueError:
        return None


def load_instruments(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Load + parse the Zerodha instruments dump. Read-only, cached by mtime.

    Raises ZerodhaResolutionError(MASTER_MISSING / MASTER_PARSE_ERROR).
    Rows with an unparseable expiry are SKIPPED (counted), not fatal.
    """
    p = _resolve_path(path)
    if not p.exists():
        raise ZerodhaResolutionError(
            ZERODHA_INSTRUMENT_MASTER_MISSING, f"Zerodha master not found: {p}"
        )

    try:
        mtime = p.stat().st_mtime
    except OSError as exc:
        raise ZerodhaResolutionError(ZERODHA_INSTRUMENT_MASTER_PARSE_ERROR, str(exc))

    cache_key = f"{p}:{mtime}"
    if _cache["key"] == cache_key and _cache["rows"] is not None:
        return _cache["rows"]

    rows: list[dict[str, Any]] = []
    skipped = 0
    try:
        with open(p, newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames is None:
                raise ZerodhaResolutionError(
                    ZERODHA_INSTRUMENT_MASTER_PARSE_ERROR, "Empty/headerless master file"
                )
            for raw in reader:
                name = (raw.get("name") or "").strip().upper()
                itype = (raw.get("instrument_type") or "").strip().upper()
                # Only index/stock options carry CE/PE; keep those rows.
                if itype not in ("CE", "PE"):
                    continue
                exp = _parse_expiry(raw.get("expiry", ""))
                if exp is None:
                    skipped += 1
                    continue
                strike = _parse_strike(raw.get("strike", ""))
                if strike is None:
                    skipped += 1
                    continue
                rows.append({
                    "instrument_token": (raw.get("instrument_token") or "").strip(),
                    "exchange_token": (raw.get("exchange_token") or "").strip(),
                    "tradingsymbol": (raw.get("tradingsymbol") or "").strip(),
                    "name": name,
                    "expiry": exp,
                    "strike": strike,
                    "tick_size": _parse_strike(raw.get("tick_size", "")) ,
                    "lot_size": _to_int(raw.get("lot_size", "")),
                    "instrument_type": itype,
                    "segment": (raw.get("segment") or "").strip().upper(),
                    "exchange": (raw.get("exchange") or "").strip().upper(),
                })
    except ZerodhaResolutionError:
        raise
    except Exception as exc:  # malformed CSV, encoding, etc.
        raise ZerodhaResolutionError(ZERODHA_INSTRUMENT_MASTER_PARSE_ERROR, str(exc))

    if skipped:
        logger.warning("ZERODHA_MASTER_ROWS_SKIPPED count=%d (bad expiry/strike)", skipped)

    _cache["key"] = cache_key
    _cache["rows"] = rows
    return rows


def _to_int(val: str) -> int | None:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def master_freshness(path: str | Path | None = None) -> dict[str, Any]:
    """Read-only freshness/health metadata for the Zerodha master. Never raises."""
    p = _resolve_path(path)
    present = p.exists()
    out: dict[str, Any] = {
        "masterPresent": present,
        "masterPath": str(p),
        "rowCount": 0,
        "optionRowCount": 0,
        "lastModifiedAt": None,
        "ageHours": None,
        "stale": None,
        "nfoOptionsCount": 0,
        "niftyOptionsCount": 0,
        "niftyLotSize": None,
        "parsedOk": False,
        "reason": None,
        "warnings": [],
    }
    if not present:
        out["reason"] = ZERODHA_INSTRUMENT_MASTER_MISSING
        return out
    try:
        mtime = p.stat().st_mtime
        now_ts = datetime.now(tz=timezone.utc).timestamp()
        age_hours = (now_ts - mtime) / 3600.0
        out["lastModifiedAt"] = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
        out["ageHours"] = round(age_hours, 2)
        out["stale"] = age_hours > STALE_THRESHOLD_HOURS
        rows = load_instruments(p)
        out["optionRowCount"] = len(rows)
        out["rowCount"] = len(rows)
        out["nfoOptionsCount"] = sum(1 for r in rows if r["exchange"] == "NFO")
        nifty_rows = [r for r in rows if r["name"] == "NIFTY"]
        out["niftyOptionsCount"] = len(nifty_rows)
        if nifty_rows:
            out["niftyLotSize"] = nifty_rows[0]["lot_size"]
        out["parsedOk"] = True
        if out["stale"]:
            out["warnings"].append(
                f"ZERODHA_MASTER_STALE ageHours={out['ageHours']} threshold={STALE_THRESHOLD_HOURS}"
            )
        if out["niftyLotSize"] is not None and out["niftyLotSize"] != EXPECTED_NIFTY_LOT_SIZE:
            out["warnings"].append(
                f"{ZERODHA_NIFTY_LOT_SIZE_UNEXPECTED} expected={EXPECTED_NIFTY_LOT_SIZE} actual={out['niftyLotSize']}"
            )
    except ZerodhaResolutionError as exc:
        out["reason"] = exc.code
    except Exception as exc:  # defensive
        out["reason"] = f"{ZERODHA_INSTRUMENT_MASTER_PARSE_ERROR}: {exc}"
    return out


def resolve_zerodha_instrument(
    canonical: CanonicalInstrument, path: str | Path | None = None
) -> BrokerInstrumentRef:
    """Resolve a CanonicalInstrument → Zerodha BrokerInstrumentRef from the master.

    Read-only. Raises ZerodhaResolutionError(MASTER_MISSING / MASTER_PARSE_ERROR /
    NOT_FOUND / AMBIGUOUS). Never returns a guessed symbol.
    """
    rows = load_instruments(path)  # raises MASTER_MISSING / PARSE_ERROR

    want_name = canonical.underlying.upper()
    want_type = canonical.option_type.upper()
    want_strike = float(canonical.strike)
    want_expiry = canonical.expiry
    want_exchange = _FNO_EXCHANGE.get(canonical.exchange.upper())

    matches = [
        r for r in rows
        if r["name"] == want_name
        and r["instrument_type"] == want_type
        and r["expiry"] == want_expiry
        and r["strike"] == want_strike
    ]

    if not matches:
        raise ZerodhaResolutionError(
            ZERODHA_INSTRUMENT_NOT_FOUND,
            f"No Zerodha instrument for {canonical} (exch={canonical.exchange}).",
        )

    if len(matches) > 1 and want_exchange:
        # Disambiguate by the mapped F&O exchange (NFO/BFO).
        narrowed = [r for r in matches if r["exchange"] == want_exchange]
        if narrowed:
            matches = narrowed

    if len(matches) > 1:
        syms = ", ".join(sorted({m["tradingsymbol"] for m in matches}))
        raise ZerodhaResolutionError(
            ZERODHA_INSTRUMENT_AMBIGUOUS,
            f"Multiple Zerodha instruments for {canonical}: {syms}",
        )

    m = matches[0]
    return BrokerInstrumentRef(
        broker=Broker.ZERODHA.value,
        canonical=canonical,
        data_symbol=None,                       # data comes from FYERS/DHAN, never Zerodha here
        execution_symbol=m["tradingsymbol"],
        instrument_token=m["instrument_token"] or None,
        security_id=None,
        exchange_segment=m["exchange"] or None,
        tradingsymbol=m["tradingsymbol"],
        lot_size=m["lot_size"],
        tick_size=m["tick_size"],
    )


def resolver_readiness(path: str | Path | None = None) -> dict[str, Any]:
    """Read-only readiness of the Zerodha instrument resolver.

    Combines master freshness with a live self-resolve probe of a real NIFTY
    option taken from the master itself (so the probe is never a fabricated
    symbol). Never raises; never calls a broker API.
    """
    fresh = master_freshness(path)
    out: dict[str, Any] = {
        "status": "BLOCKED",
        "masterPresent": fresh["masterPresent"],
        "masterPath": fresh["masterPath"],
        "rowCount": fresh["rowCount"],
        "lastModifiedAt": fresh["lastModifiedAt"],
        "ageHours": fresh["ageHours"],
        "stale": fresh["stale"],
        "nfoOptionsCount": fresh["nfoOptionsCount"],
        "niftyOptionsCount": fresh["niftyOptionsCount"],
        "niftyOptionResolution": "NOT_TESTED",
        "reason": fresh["reason"],
        "warnings": list(fresh.get("warnings", [])),
    }
    if not fresh["masterPresent"]:
        out["reason"] = ZERODHA_INSTRUMENT_MASTER_MISSING
        return out
    if not fresh["parsedOk"]:
        out["status"] = "BLOCKED"
        return out

    # Probe: resolve a real NIFTY CE row from the master.
    try:
        rows = load_instruments(path)
        sample = next((r for r in rows if r["name"] == "NIFTY" and r["instrument_type"] == "CE"), None)
        if sample is None:
            out["niftyOptionResolution"] = "FAIL"
            out["reason"] = "NO_NIFTY_OPTIONS_IN_MASTER"
            out["status"] = "UNKNOWN"
            return out
        canonical = CanonicalInstrument(
            exchange="NSE", underlying="NIFTY", segment="OPTIDX",
            expiry=sample["expiry"], strike=sample["strike"], option_type="CE",
        )
        ref = resolve_zerodha_instrument(canonical, path)
        if ref.tradingsymbol:
            out["niftyOptionResolution"] = "PASS"
            out["status"] = "READY"
            out["reason"] = None
            out["sampleTradingsymbol"] = ref.tradingsymbol
            out["niftyLotSize"] = ref.lot_size
            out["expectedNiftyLotSize"] = EXPECTED_NIFTY_LOT_SIZE
            # Lot-size warning already added by master_freshness; only add from probe
            # if freshness didn't already catch it (avoids duplicates).
            if ref.lot_size is not None and ref.lot_size != EXPECTED_NIFTY_LOT_SIZE:
                warn = f"{ZERODHA_NIFTY_LOT_SIZE_UNEXPECTED} expected={EXPECTED_NIFTY_LOT_SIZE} actual={ref.lot_size}"
                if warn not in out["warnings"]:
                    out["warnings"].append(warn)

            # Non-blocking BANKNIFTY lot-size sanity probe — ONLY when the master
            # carries BANKNIFTY options. Best-effort: a BANKNIFTY hiccup must never
            # change the NIFTY-driven READY status or raise. LIVE stays blocked
            # regardless (execution gating is elsewhere).
            try:
                bn_sample = next(
                    (r for r in rows if r["name"] == "BANKNIFTY" and r["instrument_type"] == "CE"),
                    None,
                )
                if bn_sample is not None:
                    bn_ref = resolve_zerodha_instrument(
                        CanonicalInstrument(
                            exchange="NSE", underlying="BANKNIFTY", segment="OPTIDX",
                            expiry=bn_sample["expiry"], strike=bn_sample["strike"], option_type="CE",
                        ),
                        path,
                    )
                    out["bankniftyLotSize"] = bn_ref.lot_size
                    out["expectedBankniftyLotSize"] = EXPECTED_BANKNIFTY_LOT_SIZE
                    if bn_ref.lot_size is not None and bn_ref.lot_size != EXPECTED_BANKNIFTY_LOT_SIZE:
                        out["warnings"].append(
                            f"{ZERODHA_BANKNIFTY_LOT_SIZE_UNEXPECTED} "
                            f"expected={EXPECTED_BANKNIFTY_LOT_SIZE} actual={bn_ref.lot_size}"
                        )
            except Exception:  # noqa: BLE001 — BANKNIFTY probe is best-effort, never blocks
                pass
        else:
            out["niftyOptionResolution"] = "FAIL"
            out["status"] = "UNKNOWN"
    except ZerodhaResolutionError as exc:
        out["niftyOptionResolution"] = "FAIL"
        out["status"] = "BLOCKED"
        out["reason"] = exc.code
    except Exception as exc:  # defensive — readiness must never raise
        out["niftyOptionResolution"] = "FAIL"
        out["status"] = "UNKNOWN"
        out["reason"] = str(exc)
    return out
