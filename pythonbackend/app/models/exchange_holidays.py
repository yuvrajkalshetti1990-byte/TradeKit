"""
Exchange-aware holiday calendar abstraction (MC2). READ-ONLY.

Lets callers ask `is_exchange_holiday("NSE"|"BSE", date)` and map indices to
exchanges, without each consumer knowing about the NSE-specific helper.

  NIFTY / BANKNIFTY → NSE   (existing static NSE 2026 calendar — authoritative)
  SENSEX            → BSE   (no calendar yet → isHoliday=null, honestly MISSING)

PURE / READ-ONLY: no network, no DB, no trading-state mutation. This is NOT a
trading gate — it only improves observability (MC1 session-state). NSE dates are
reused from nse_holidays.py (not duplicated). BSE is NEVER faked from NSE.

To add a real BSE calendar later (MC2+/SM2B-era), create a module like
`bse_holidays.py` (clearly labelled BSE_STATIC_2026, official dates only) and
wire it into `_bse_holiday()` below — that is the single change point.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

_IST = ZoneInfo("Asia/Kolkata")

# Centralized index → exchange mapping (single source of truth).
_INDEX_EXCHANGE: dict[str, str] = {
    "NIFTY": "NSE",
    "BANKNIFTY": "NSE",
    "SENSEX": "BSE",
}
SUPPORTED_INDICES: tuple[str, ...] = tuple(_INDEX_EXCHANGE.keys())

NSE_SOURCE_LABEL = "NSE_STATIC_2026"
# When a real BSE calendar module is added, set this to e.g. "BSE_STATIC_2026"
# and implement _bse_holiday(). Until then BSE stays honestly MISSING.
BSE_SOURCE_LABEL: str | None = None


@dataclass(frozen=True)
class HolidayResult:
    exchange: str
    date: str                 # ISO yyyy-mm-dd (IST)
    isHoliday: bool | None    # None = unknown (no calendar source)
    holidayName: str | None
    source: str | None
    sourceStatus: str         # AVAILABLE | MISSING | UNKNOWN_EXCHANGE
    warnings: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "exchange": self.exchange,
            "date": self.date,
            "isHoliday": self.isHoliday,
            "holidayName": self.holidayName,
            "holidaySource": self.source,
            "holidaySourceStatus": self.sourceStatus,
            "warnings": list(self.warnings),
        }


def get_exchange_for_index(index: str) -> str | None:
    """Map an index to its exchange, or None if unsupported."""
    return _INDEX_EXCHANGE.get((index or "").strip().upper())


def get_holiday_source_status(exchange: str) -> dict[str, Any]:
    """Return source metadata for an exchange (no date lookup)."""
    ex = (exchange or "").strip().upper()
    if ex == "NSE":
        return {"exchange": "NSE", "holidaySource": NSE_SOURCE_LABEL, "holidaySourceStatus": "AVAILABLE"}
    if ex == "BSE":
        status = "AVAILABLE" if BSE_SOURCE_LABEL else "MISSING"
        return {"exchange": "BSE", "holidaySource": BSE_SOURCE_LABEL, "holidaySourceStatus": status}
    return {"exchange": ex, "holidaySource": None, "holidaySourceStatus": "UNKNOWN_EXCHANGE"}


def _to_ist_date(when: datetime | date) -> date:
    if isinstance(when, datetime):
        ist = when.astimezone(_IST) if when.tzinfo else when.replace(tzinfo=_IST)
        return ist.date()
    return when


def _nse_holiday(d: date) -> HolidayResult:
    # Reuse the existing authoritative NSE helper (no date-list duplication).
    from app.models.nse_holidays import is_nse_holiday
    dt = datetime(d.year, d.month, d.day, tzinfo=_IST)
    return HolidayResult(
        exchange="NSE",
        date=d.isoformat(),
        isHoliday=bool(is_nse_holiday(dt)),
        holidayName=None,  # existing NSE source carries dates only, not names
        source=NSE_SOURCE_LABEL,
        sourceStatus="AVAILABLE",
        warnings=[],
    )


def _bse_holiday(d: date) -> HolidayResult:
    # No authoritative BSE calendar in the repo yet → honestly UNKNOWN.
    # NEVER reuse NSE dates here (would silently fake BSE). Single change point
    # when a real BSE_STATIC_2026 module is added.
    return HolidayResult(
        exchange="BSE",
        date=d.isoformat(),
        isHoliday=None,
        holidayName=None,
        source=BSE_SOURCE_LABEL,
        sourceStatus="MISSING",
        warnings=["BSE_HOLIDAY_CALENDAR_MISSING"],
    )


def is_exchange_holiday(exchange: str, when: datetime | date) -> HolidayResult:
    """Return holiday info for an exchange on a given date/datetime (IST).

    NSE → real lookup. BSE → UNKNOWN (null) until a calendar is added. Unknown
    exchange → UNKNOWN_EXCHANGE.
    """
    ex = (exchange or "").strip().upper()
    d = _to_ist_date(when)
    if ex == "NSE":
        return _nse_holiday(d)
    if ex == "BSE":
        return _bse_holiday(d)
    return HolidayResult(
        exchange=ex,
        date=d.isoformat(),
        isHoliday=None,
        holidayName=None,
        source=None,
        sourceStatus="UNKNOWN_EXCHANGE",
        warnings=["UNSUPPORTED_EXCHANGE"],
    )
