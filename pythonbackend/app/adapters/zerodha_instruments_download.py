"""LIVE-13 — Zerodha instrument-master downloader.

The resolver (``zerodha_resolver``) only LOADS and freshness-checks a local
``data/zerodha/instruments.csv``; it never fetches it. This module fills that gap:
it downloads the Kite instruments dump and writes the CSV atomically, but ONLY when
the master is missing or stale (per ``master_freshness``). It is a read-only GET
against Kite's public instruments dump — never a broker mutation.

Triggered automatically by the execution orchestrator's auto-recovery. Fail-closed:
any error returns ``downloaded=False`` and leaves the existing CSV untouched.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Kite's full instruments dump (public CSV; auth header sent when creds are available).
KITE_INSTRUMENTS_URL = "https://api.kite.trade/instruments"

# Minimum sanity: the dump must have these columns or we refuse to overwrite.
_REQUIRED_COLUMNS = ("instrument_token", "tradingsymbol", "instrument_type", "strike")


def _master_path() -> Path:
    from app.adapters.zerodha_resolver import DEFAULT_MASTER_PATH
    return Path(DEFAULT_MASTER_PATH)


def _fetch_csv(url: str, headers: dict[str, str], timeout: float = 30.0) -> str:
    """Blocking GET returning the CSV body as text. Raises on HTTP/network error."""
    import urllib.request
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — fixed Kite host
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def _valid_instruments_csv(text: str) -> bool:
    head = (text or "").splitlines()[:1]
    if not head:
        return False
    header = head[0].lower()
    return all(col in header for col in _REQUIRED_COLUMNS)


async def download_instruments(*, force: bool = False) -> dict[str, Any]:
    """Download the Kite instruments dump → ``data/zerodha/instruments.csv`` (atomic).

    Only downloads when the master is missing/stale (or ``force=True``). Returns a
    structured result; never raises."""
    # 1. Freshness short-circuit — do NOT download on every startup.
    try:
        from app.adapters.zerodha_resolver import master_freshness
        fr = master_freshness()
    except Exception:
        fr = {"masterPresent": False, "stale": True}
    if fr.get("masterPresent") and not fr.get("stale") and not force:
        return {"downloaded": False, "reason": "FRESH", "freshness": fr}

    # 2. Build headers (auth optional — the dump is public, but send token when present).
    headers = {"X-Kite-Version": "3", "User-Agent": "tradingUi-live13/1.0"}
    try:
        from app.adapters.zerodha_readonly import get_readonly_zerodha_creds
        creds = get_readonly_zerodha_creds()
        if creds:
            api_key, access_token = creds
            headers["Authorization"] = f"token {api_key}:{access_token}"
    except Exception:
        pass  # public endpoint — proceed without auth

    # 3. Rate-limit (shared Zerodha bucket) then fetch off the event loop.
    try:
        from app.adapters.broker_rate_limit import get_rate_limiter
        get_rate_limiter("ZERODHA").allow(1)
    except Exception:
        pass
    try:
        text = await asyncio.to_thread(_fetch_csv, KITE_INSTRUMENTS_URL, headers)
    except Exception as exc:  # noqa: BLE001
        logger.warning("INSTRUMENT_DOWNLOAD_FAILED | %s: %s", type(exc).__name__, exc)
        return {"downloaded": False, "reason": f"FETCH_ERROR:{type(exc).__name__}"}

    # 4. Validate before overwriting (never replace a good master with garbage).
    if not _valid_instruments_csv(text):
        logger.warning("INSTRUMENT_DOWNLOAD_INVALID | dump did not contain expected columns")
        return {"downloaded": False, "reason": "INVALID_CSV"}

    row_count = max(0, len(text.splitlines()) - 1)

    # 5. Atomic write (temp → rename).
    try:
        path = _master_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".csv.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("INSTRUMENT_DOWNLOAD_WRITE_FAILED | %s", type(exc).__name__)
        return {"downloaded": False, "reason": f"WRITE_ERROR:{type(exc).__name__}"}

    logger.warning("INSTRUMENT_DOWNLOAD_OK | rows=%s | path=%s", row_count, str(path))
    return {"downloaded": True, "reason": "REFRESHED", "rowCount": row_count}
