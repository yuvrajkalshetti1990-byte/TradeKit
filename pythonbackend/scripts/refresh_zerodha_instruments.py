#!/usr/bin/env python3
"""
LIVE-6B-PRE1 — Zerodha instrument master refresh (read-only, CLI-only).

Downloads the Zerodha instruments dump from https://api.kite.trade/instruments,
validates it, and atomically replaces pythonbackend/data/zerodha/instruments.csv.

DOES NOT place orders. DOES NOT touch StrategyRunner. DOES NOT enable live execution.
Download happens only when this script is run explicitly — NEVER on order submit.

Credential source priority (LIVE-6B-PRE1B fix):
  1. ENV: ZERODHA_API_KEY + ZERODHA_ACCESS_TOKEN shell environment variables
  2. BROKER_REGISTRY: enabled Zerodha account in broker_registry.json with a stored
     access token (set by Broker Routing → Login / Token flow). Preferred account
     has strategyExecution role and tokenStatus=VALID.
  If neither source provides both key and token, the script exits with a clear error.

Usage:
    ../.venv/bin/python3 scripts/refresh_zerodha_instruments.py

Exit codes:
    0 — success
    1 — validation, network, or credential failure
"""

from __future__ import annotations

import csv
import io
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

# Bootstrap pythonbackend/ onto sys.path (script lives in scripts/).
_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

from app.config import DATA_DIR  # noqa: E402
from app.adapters.zerodha_resolver import (  # noqa: E402
    EXPECTED_NIFTY_LOT_SIZE,
    STALE_THRESHOLD_HOURS,
    master_freshness,
)

INSTRUMENTS_URL = "https://api.kite.trade/instruments"
DEFAULT_DEST = DATA_DIR / "zerodha" / "instruments.csv"

REQUIRED_COLUMNS = {
    "instrument_token", "tradingsymbol", "name", "expiry",
    "strike", "tick_size", "lot_size", "instrument_type", "segment", "exchange",
}

# Injectable type for test mocking — takes (url, headers) returns (status_code, body_bytes)
HttpGet = Callable[[str, dict[str, str]], tuple[int, bytes]]


class InstrumentRefreshError(Exception):
    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or code)


def _default_http_get(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
    import httpx  # lazy — not imported at module level
    resp = httpx.Client(timeout=30.0).get(url, headers=headers)
    return resp.status_code, resp.content


def validate_instruments_csv(content: bytes) -> dict[str, Any]:
    """Validate raw CSV bytes. Returns stats dict or raises InstrumentRefreshError."""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InstrumentRefreshError("ZERODHA_MASTER_DECODE_ERROR", str(exc))

    reader = csv.DictReader(io.StringIO(text))
    fieldnames = set(reader.fieldnames or [])
    missing = REQUIRED_COLUMNS - fieldnames
    if missing:
        raise InstrumentRefreshError(
            "ZERODHA_MASTER_MISSING_COLUMNS",
            f"Missing columns: {sorted(missing)}",
        )

    rows = list(reader)
    if not rows:
        raise InstrumentRefreshError("ZERODHA_MASTER_EMPTY", "CSV has header but no data rows")

    nfo_options = [
        r for r in rows
        if r.get("exchange", "").strip().upper() == "NFO"
        and r.get("instrument_type", "").strip().upper() in ("CE", "PE")
    ]
    if not nfo_options:
        raise InstrumentRefreshError(
            "ZERODHA_MASTER_NO_NFO_OPTIONS",
            "No NFO CE/PE rows found — likely wrong content or truncated download",
        )

    nifty_rows = [
        r for r in nfo_options
        if r.get("name", "").strip().upper() == "NIFTY"
    ]
    if not nifty_rows:
        raise InstrumentRefreshError(
            "ZERODHA_MASTER_NO_NIFTY_OPTIONS",
            "No NIFTY NFO CE/PE rows found",
        )

    nifty_lot = None
    try:
        nifty_lot = int(float(nifty_rows[0].get("lot_size", "") or ""))
    except (ValueError, TypeError):
        pass

    warnings: list[str] = []
    if nifty_lot is not None and nifty_lot != EXPECTED_NIFTY_LOT_SIZE:
        warnings.append(
            f"ZERODHA_NIFTY_LOT_SIZE_UNEXPECTED expected={EXPECTED_NIFTY_LOT_SIZE} actual={nifty_lot}"
        )

    return {
        "totalRows": len(rows),
        "nfoOptionsCount": len(nfo_options),
        "niftyOptionsCount": len(nifty_rows),
        "niftyLotSize": nifty_lot,
        "warnings": warnings,
    }


def refresh_instruments(
    *,
    api_key: str,
    access_token: str,
    dest: Path | None = None,
    http_get: HttpGet = _default_http_get,
) -> dict[str, Any]:
    """Download, validate, and atomically write the Zerodha instruments master.

    Returns a result dict with status, path, stats, and warnings.
    Raises InstrumentRefreshError on network, validation, or write failure.
    """
    target = dest if dest is not None else DEFAULT_DEST
    target.parent.mkdir(parents=True, exist_ok=True)

    headers = {
        "X-Kite-Version": "3",
        "Authorization": f"token {api_key}:{access_token}",
    }

    status_code, body = http_get(INSTRUMENTS_URL, headers)
    if status_code != 200:
        raise InstrumentRefreshError(
            "ZERODHA_MASTER_DOWNLOAD_FAILED",
            f"HTTP {status_code} from {INSTRUMENTS_URL}",
        )
    if not body:
        raise InstrumentRefreshError("ZERODHA_MASTER_EMPTY_RESPONSE", "Empty response body")

    stats = validate_instruments_csv(body)

    # Atomic write: temp file in same directory → validate → rename
    tmp_path: Path | None = None
    try:
        fd, tmp_str = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
        tmp_path = Path(tmp_str)
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        tmp_path.rename(target)
        tmp_path = None  # renamed — don't delete
    except OSError as exc:
        raise InstrumentRefreshError("ZERODHA_MASTER_WRITE_ERROR", str(exc))
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    now_iso = datetime.now(tz=timezone.utc).isoformat()
    # LIVE-10A P1 — provisioning metadata. ageHours is ~0 immediately after an
    # atomic write; computed from the file mtime so it is the real value.
    try:
        age_hours = round(
            (datetime.now(tz=timezone.utc).timestamp() - target.stat().st_mtime) / 3600.0, 4)
    except OSError:
        age_hours = 0.0
    return {
        "status": "OK",
        "path": str(target),
        "downloadedAt": now_iso,
        # provisioning metadata (LIVE-10A)
        "generatedAt": now_iso,
        "rowCount": stats["totalRows"],
        "ageHours": age_hours,
        "source": INSTRUMENTS_URL,
        "totalRows": stats["totalRows"],
        "nfoOptionsCount": stats["nfoOptionsCount"],
        "niftyOptionsCount": stats["niftyOptionsCount"],
        "niftyLotSize": stats["niftyLotSize"],
        "warnings": stats["warnings"],
    }


def load_zerodha_instrument_refresh_credentials() -> tuple[str, str, str]:
    """Return (api_key, access_token, source) for instrument master refresh.

    source is "ENV" or "BROKER_REGISTRY". Raises InstrumentRefreshError with
    code ZERODHA_CREDENTIALS_UNAVAILABLE if neither source works.
    Never logs or prints the returned token values.
    """
    # 1. Explicit env vars — highest priority
    env_key = os.getenv("ZERODHA_API_KEY", "").strip()
    env_token = os.getenv("ZERODHA_ACCESS_TOKEN", "").strip()
    if env_key and env_token:
        return env_key, env_token, "ENV"

    # 2. Broker registry fallback
    try:
        from app.services.broker_registry import get_zerodha_instrument_refresh_creds
        creds = get_zerodha_instrument_refresh_creds()
        if creds:
            return creds[0], creds[1], "BROKER_REGISTRY"
    except Exception:
        pass

    # 3. Neither source provided credentials
    raise InstrumentRefreshError(
        "ZERODHA_CREDENTIALS_UNAVAILABLE",
        "set ZERODHA_API_KEY/ZERODHA_ACCESS_TOKEN or add a valid Zerodha account "
        "in Broker Routing Settings (Settings → Broker → Login / Token)",
    )


def _print_status() -> int:
    """LIVE-8C P1 — read-only master status (no network). Sourced from the real
    resolver_readiness() file check."""
    from app.adapters.zerodha_resolver import resolver_readiness
    rr = resolver_readiness()
    print("\n--- Zerodha instrument master STATUS (read-only) ---")
    print(json.dumps(rr, indent=2, default=str))
    print(f"\n  status       : {rr.get('status')}")
    print(f"  masterPresent: {rr.get('masterPresent')}")
    print(f"  rowCount     : {rr.get('rowCount')}")
    print(f"  ageHours     : {rr.get('ageHours')}")
    print(f"  stale        : {rr.get('stale')}")
    if rr.get("reason"):
        print(f"  reason       : {rr.get('reason')}")
    # Fail-closed exit code: 0 only when READY and not stale.
    return 0 if (rr.get("status") == "READY" and not rr.get("stale")) else 1


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Zerodha instrument master refresh/status")
    ap.add_argument("--status", action="store_true",
                    help="read-only master status (resolver_readiness); no download")
    ap.add_argument("--refresh", action="store_true",
                    help="download + validate + atomically replace the master (default action)")
    args = ap.parse_args()
    if args.status:
        return _print_status()
    # --refresh is the default action; the flag is accepted explicitly for clarity.
    print("\n--- LIVE-6B-PRE1B: Zerodha instrument master refresh ---")
    print(f"  destination : {DEFAULT_DEST}")
    print(f"  source      : {INSTRUMENTS_URL}")
    print()

    # Resolve credentials — env first, then broker registry
    try:
        api_key, access_token, cred_source = load_zerodha_instrument_refresh_credentials()
    except InstrumentRefreshError as exc:
        print(f"\n--- FAILED: {exc.code} ---")
        print(f"  detail: {exc}")
        return 1

    # Print source but NEVER the token or key value
    print(f"  credentialSource : {cred_source}")
    print(f"  tokenPresent     : true")
    print()

    # Show current freshness before refresh
    pre = master_freshness()
    if pre["masterPresent"]:
        print(f"  existing master : ageHours={pre['ageHours']}  stale={pre['stale']}")
        print(f"                    nfoOptions={pre['nfoOptionsCount']}  niftyOptions={pre['niftyOptionsCount']}")
    else:
        print("  existing master : NOT PRESENT")
    print()

    try:
        result = refresh_instruments(api_key=api_key, access_token=access_token)
    except InstrumentRefreshError as exc:
        print(f"\n--- FAILED: {exc.code} ---")
        print(f"  detail: {exc}")
        return 1
    except Exception as exc:
        print(f"\n--- UNEXPECTED ERROR: {exc} ---")
        return 1

    # Add credentialSource to result for the JSON summary
    result["credentialSource"] = cred_source

    print(json.dumps(result, indent=2, default=str))

    if result.get("warnings"):
        print("\nWARNINGS:")
        for w in result["warnings"]:
            print(f"  {w}")

    print(f"\n--- OK: master written to {result['path']} ---")
    print(f"  credentialSource : {cred_source}")
    print(f"  totalRows        : {result['totalRows']}")
    print(f"  nfoOptionsCount  : {result['nfoOptionsCount']}")
    print(f"  niftyLotSize     : {result['niftyLotSize']} (expected {EXPECTED_NIFTY_LOT_SIZE})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
