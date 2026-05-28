import json
import logging
import time
from typing import Any

import httpx
from datetime import datetime
from zoneinfo import ZoneInfo

from app.config import USER_AGENT

logger = logging.getLogger(__name__)

nse_cookies = ""
cookie_timestamp = 0.0
COOKIE_TTL = 60_000


async def get_nse_cookies() -> str:
    global cookie_timestamp, nse_cookies

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        response = await client.get(
            "https://www.nseindia.com",
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
    nse_cookies = "; ".join(f"{key}={value}" for key, value in response.cookies.items())
    cookie_timestamp = time.time() * 1000
    return nse_cookies


async def fetch_market_index_data(index_name: str) -> dict[str, Any] | None:
    """Generic NSE scraper for any index (NIFTY 50, NIFTY BANK, INDIA VIX)"""
    url = f"https://www.nseindia.com/api/equity-stockIndices?index={index_name.replace(' ', '%20')}"
    try:
        response = await nse_fetch(url, "https://www.nseindia.com/market-data/live-equity-market")
        data = response.json()
        rows = data.get("data")
        return rows[0] if isinstance(rows, list) and rows else None
    except Exception:
        return None

async def fetch_nifty_data() -> dict[str, Any] | None:
    return await fetch_market_index_data("NIFTY 50")


async def nse_fetch(url: str, referer: str) -> httpx.Response:
    global nse_cookies

    if not nse_cookies or (time.time() * 1000) - cookie_timestamp > COOKIE_TTL:
        await get_nse_cookies()

    async def do_fetch() -> httpx.Response:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            return await client.get(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Cookie": nse_cookies,
                    "Accept": "application/json",
                    "Referer": referer,
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )

    response = await do_fetch()
    if response.status_code in {401, 403}:
        await get_nse_cookies()
        response = await do_fetch()
    return response


async def fetch_nifty_chain() -> dict[str, Any] | None:
    response = await nse_fetch(
        "https://www.nseindia.com/api/option-chain-indices?symbol=NIFTY",
        "https://www.nseindia.com/option-chain",
    )
    try:
        data = response.json()
        return data.get("records")
    except (json.JSONDecodeError, AttributeError, Exception) as e:
        logger.error(f"Failed to parse Nifty chain JSON: {e}")
        return None


async def fetch_nifty_intraday() -> list[list[float]] | None:
    response = await nse_fetch(
        "https://www.nseindia.com/api/chart-databyindex?index=NIFTY%2050",
        "https://www.nseindia.com/market-data/live-equity-market",
    )
    try:
        data = response.json()
    except (json.JSONDecodeError, AttributeError, Exception) as e:
        logger.error(f"Failed to parse Nifty intraday JSON: {e}")
        return None
    raw_series = data.get("grapthData") or data.get("grappiData") or data.get("graphData")
    if not isinstance(raw_series, list):
        return None

    normalized: list[list[float]] = []
    for point in raw_series:
        if isinstance(point, (list, tuple)) and len(point) >= 2:
            ts = _to_float(point[0])
            price = _to_float(point[1])
        elif isinstance(point, dict):
            ts = _to_float(point.get("x") or point.get("time") or point.get("timestamp"))
            price = _to_float(point.get("y") or point.get("price") or point.get("close") or point.get("value"))
        else:
            continue

        if ts is not None and price is not None:
            normalized.append([ts, price])

    return normalized or None


def _to_float(value: Any) -> float | None:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if numeric == numeric and numeric not in {float("inf"), float("-inf")} else None


def is_market_open_at(dt_ist: datetime) -> bool:
    """Return True if *dt_ist* falls within an active NSE trading session.

    Checks in order:
      1. Weekend (Sat/Sun) → False
      2. NSE declared holiday → False
      3. Outside 09:15–15:31 IST → False  (15:31 allows final-candle processing)
      4. Otherwise → True

    Accepts tz-aware or tz-naive datetimes; naive treated as IST.
    This is the injectable helper for unit tests — pass any datetime.
    is_market_open() and is_trading_session() both delegate here.
    """
    from app.models.nse_holidays import is_nse_holiday
    IST = ZoneInfo("Asia/Kolkata")
    if dt_ist.tzinfo is None:
        dt_ist = dt_ist.replace(tzinfo=IST)
    else:
        dt_ist = dt_ist.astimezone(IST)

    if dt_ist.weekday() > 4:          # Saturday=5, Sunday=6
        return False
    if is_nse_holiday(dt_ist):
        return False

    start_time = dt_ist.replace(hour=9, minute=15, second=0, microsecond=0)
    end_time = dt_ist.replace(hour=15, minute=31, second=0, microsecond=0)
    return start_time <= dt_ist <= end_time


def is_trading_session(dt: datetime) -> bool:
    """Check if a specific datetime is within an active NSE trading session (holiday-aware).

    Delegates to is_market_open_at(). Preserves the original signature used across the
    codebase (strategy_runner, trade_state, etc.).
    """
    return is_market_open_at(dt)


def is_market_open() -> bool:
    """Check if current system time is within NSE market hours (holiday-aware)."""
    IST = ZoneInfo("Asia/Kolkata")
    return is_market_open_at(datetime.now(IST))
