"""
NSE trading holiday calendar — static configuration.

Source: Zerodha Market Intelligence holiday calendar
        https://zerodha.com/marketintel/holiday-calendar/
        (aggregates from NSE official circulars)
Segment: Equity / Equity Derivatives (F&O)

All dates below are official NSE trading holidays — no estimates.
Dates falling on weekends are excluded (exchange is already closed on those days).

Update this file each year when NSE publishes the annual holiday circular.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

_IST = ZoneInfo("Asia/Kolkata")

# ---------------------------------------------------------------------------
# 2026 NSE equity / equity-derivatives trading holidays
# Source: https://zerodha.com/marketintel/holiday-calendar/
# ---------------------------------------------------------------------------
_NSE_HOLIDAYS_2026: frozenset[str] = frozenset({
    "2026-01-15",  # Municipal Corporation Elections, Maharashtra (Thursday)
    "2026-01-26",  # Republic Day (Monday)
    "2026-03-03",  # Holi (Tuesday)
    "2026-03-26",  # Shri Ram Navami (Thursday)
    "2026-03-31",  # Shri Mahavir Jayanti (Tuesday)
    "2026-04-03",  # Good Friday (Friday)
    "2026-04-14",  # Dr. Baba Saheb Ambedkar Jayanti (Tuesday)
    "2026-05-01",  # Maharashtra Day (Friday)
    "2026-05-28",  # Bakri Eid / Eid ul-Adha (Thursday)
    "2026-06-26",  # Moharram (Friday)
    "2026-09-14",  # Ganesh Chaturthi (Monday)
    "2026-10-02",  # Mahatma Gandhi Jayanti (Friday)
    "2026-10-20",  # Dussehra (Tuesday)
    "2026-11-10",  # Diwali - Balipratipada (Tuesday)
    "2026-11-24",  # Prakash Gurpurb Sri Guru Nanak Dev (Tuesday)
    "2026-12-25",  # Christmas (Friday)
})

# Single lookup table spanning all supported years.
_ALL_HOLIDAYS: frozenset[str] = _NSE_HOLIDAYS_2026


def is_nse_holiday(dt: datetime) -> bool:
    """Return True if *dt* falls on a declared NSE trading holiday.

    Accepts tz-aware or tz-naive datetimes; naive datetimes are treated as IST.
    Weekend check is NOT included here — callers handle weekday separately.
    Pure, deterministic, no network, no DB.
    """
    ist = dt.astimezone(_IST) if dt.tzinfo else dt.replace(tzinfo=_IST)
    return ist.strftime("%Y-%m-%d") in _ALL_HOLIDAYS
