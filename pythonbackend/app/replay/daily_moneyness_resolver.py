"""
Replay-1 — Daily moneyness resolver (replay lab only, read-only).

For a SINGLE historical replay date this resolver answers:

  1. What was the daily reference price?            (resolve_reference_price)
  2. What is the ATM for that reference?            (auto-strike HALF_UP rounding)
  3. What are the S1-S5 moneyness strikes?          (auto-strike ladder offsets)
  4. Which expiry applied AS OF that date?          (resolve_expiry_for_date)
  5. What are the CE/PE Fyers symbols, and are      (build + validate vs master)
     they present in the Fyers symbol master?

The headline rule (CLAUDE.md / task): each replay date MUST resolve its own
ATM/S1-S5. This module never reuses "today's" strikes for a past/other date —
the expiry is resolved relative to ``trade_date``, not to the wall clock.

Hard isolation (mirrors app/replay/__init__.py):
  - No StrategyRunner, no config save/hot-reload, no broker orders, no live WS.
  - No production DB writes. The only DB touch is a read-only SELECT against the
    market_data key-value store for LIVE_RECORDED reference (best effort).
  - ATM rounding + ladder offsets + expiry classification are IMPORTED from the
    proven auto-strike route so replay and production preview stay bit-identical.

NIFTY only for this phase. Non-NIFTY returns REPLAY_INDEX_NOT_SUPPORTED_IN_PHASE
(SENSEX/BSE holiday logic is deliberately NOT implemented here).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date as _date
from typing import Any

import app.models.symbol_master as sm
from app.routes.auto_strike_routes import (
    _LABELS,
    _ROLES,
    _classify_expiries,
    _ladder_offsets,
    _nearest_step_half_up,
)
from app.strategy.data_engine import build_fyers_symbol

logger = logging.getLogger(__name__)

# Phase scope: NIFTY/NSE only. SENSEX (BSE) is explicitly out of scope.
_SUPPORTED_INDICES: frozenset[str] = frozenset({"NIFTY"})
_INDEX_EXCHANGE: dict[str, str] = {"NIFTY": "NSE"}
_SPOT_SYMBOL: dict[str, str] = {"NIFTY": "NSE:NIFTY50-INDEX"}
_DEFAULT_ATM_STEP: dict[str, int] = {"NIFTY": 50}
_EXPIRY_SOURCE = "FYERS_SYMBOL_MASTER"
_EXPIRY_ANCHORED_ON = "trade_date"

# A CURRENT_WEEKLY expiry is at most ~7 days after the trade date. If the nearest
# master expiry >= trade_date is further out than this, the real weekly for that
# date has already expired and been dropped from the master snapshot — we cannot
# represent the historical contract, so we return REPLAY_EXPIRY_UNAVAILABLE
# rather than silently using a wrong (far) expiry.
_WEEKLY_GAP_MAX_DAYS = 10


# ──────────────────────────────────────────────────────────────────────────────
# Result model
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class LadderStrike:
    label: str
    role: str
    strike: int
    ce_symbol: str | None = None
    pe_symbol: str | None = None
    ce_found: bool = False
    pe_found: bool = False
    validation_status: str = "FAIL"   # PASS / FAIL


@dataclass
class DailyMoneynessResolution:
    """Per-date resolution result. ``ok`` true only when reference + expiry +
    symbol validation all succeed (or allow_degraded downgraded a symbol FAIL)."""
    date: str
    index: str
    exchange: str
    reference_price: float | None = None
    reference_source: str | None = None
    atm: int | None = None
    atm_step: int | None = None
    expiry: str | None = None
    expiry_mode: str | None = None
    expiry_source: str | None = None
    expiry_anchored_on: str | None = None
    available_expiries_considered: list[str] = field(default_factory=list)
    ladder: list[LadderStrike] = field(default_factory=list)
    validation_status: str = "FAIL"        # PASS / FAIL / DEGRADED
    missing_symbols: list[str] = field(default_factory=list)
    total_symbols: int = 0
    found_symbols: int = 0
    warnings: list[str] = field(default_factory=list)
    error_code: str | None = None          # set when a stage hard-fails
    error_message: str | None = None

    @property
    def ok(self) -> bool:
        return self.error_code is None and self.validation_status in ("PASS", "DEGRADED")

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "index": self.index,
            "exchange": self.exchange,
            "referencePrice": self.reference_price,
            "referenceSource": self.reference_source,
            "atm": self.atm,
            "atmStep": self.atm_step,
            "expiry": self.expiry,
            "resolvedExpiry": self.expiry,
            "expiryMode": self.expiry_mode,
            "expirySource": self.expiry_source,
            "expiryAnchoredOn": self.expiry_anchored_on,
            "availableExpiriesConsidered": self.available_expiries_considered,
            "ladder": [
                {
                    "label": s.label,
                    "role": s.role,
                    "strike": s.strike,
                    "ceSymbol": s.ce_symbol,
                    "peSymbol": s.pe_symbol,
                    "ceFound": s.ce_found,
                    "peFound": s.pe_found,
                    "validationStatus": s.validation_status,
                }
                for s in self.ladder
            ],
            "symbols": {
                s.label: {
                    "CE": s.ce_symbol,
                    "PE": s.pe_symbol,
                    "ceFound": s.ce_found,
                    "peFound": s.pe_found,
                }
                for s in self.ladder
            },
            "validationStatus": self.validation_status,
            "missingSymbols": self.missing_symbols,
            "totalSymbols": self.total_symbols,
            "foundSymbols": self.found_symbols,
            "warnings": self.warnings,
            "errorCode": self.error_code,
            "errorMessage": self.error_message,
        }

    def strikes_override(self) -> list[dict[str, Any]]:
        """S1-S5 override list for run_replay(strikes_override=...)."""
        return [
            {"label": s.label, "price": float(s.strike), "enabled": True}
            for s in self.ladder
        ]

    def expiry_override(self) -> tuple[int, int, int] | None:
        if not self.expiry:
            return None
        d = _date.fromisoformat(self.expiry)
        return (d.year % 100, d.month, d.day)


# ──────────────────────────────────────────────────────────────────────────────
# Reference price (REPLAY-1B)
# ──────────────────────────────────────────────────────────────────────────────

async def resolve_reference_price(
    index: str,
    trade_date: _date,
    reference_source: str = "REST_INDEX_QUOTE_HISTORY",
    manual_reference_price: float | None = None,
) -> tuple[float | None, str | None, str | None]:
    """Resolve the daily reference index price for ``trade_date``.

    Returns (price, source_label, error_code). Exactly one of price/error is set.

    Supported reference_source values:
      AUTO                      — try LIVE_RECORDED then REST then fail.
      LIVE_RECORDED_INDEX_QUOTE — local market_data store, only if its stored
                                  date == trade_date (best effort).
      REST_INDEX_QUOTE_HISTORY  — Fyers index history; uses the trade-date
                                  09:15 candle OPEN as the daily reference.
      MANUAL_REFERENCE          — debug only; uses manual_reference_price.

    NEVER infers the index level from option/straddle prices.
    """
    mode = (reference_source or "").strip().upper()

    if mode == "MANUAL_REFERENCE":
        if manual_reference_price is None or manual_reference_price <= 0:
            return None, None, "REFERENCE_PRICE_UNAVAILABLE"
        return float(manual_reference_price), "MANUAL_REFERENCE", None

    if mode in ("AUTO", "LIVE_RECORDED_INDEX_QUOTE"):
        price = await _live_recorded_reference(index, trade_date)
        if price is not None:
            return price, "LIVE_RECORDED_INDEX_QUOTE", None
        if mode == "LIVE_RECORDED_INDEX_QUOTE":
            return None, None, "REFERENCE_PRICE_UNAVAILABLE"
        # AUTO falls through to REST

    if mode in ("AUTO", "REST_INDEX_QUOTE_HISTORY"):
        price = await _rest_index_open(index, trade_date)
        if price is not None:
            return price, "REST_INDEX_QUOTE_HISTORY", None
        return None, None, "REFERENCE_PRICE_UNAVAILABLE"

    return None, None, "REFERENCE_PRICE_UNAVAILABLE"


async def _live_recorded_reference(index: str, trade_date: _date) -> float | None:
    """Best-effort read of the market_data key-value store (read-only SELECT).

    Only NIFTY has a recorded spot key, and only the most-recent value is kept,
    so this returns a price only when the stored date matches trade_date.
    """
    if index != "NIFTY":
        return None
    try:
        from db.models import load_market_data
        stored_date = await load_market_data("last_nifty_spot_date")
        if not stored_date or stored_date[:10] != trade_date.isoformat():
            return None
        raw = await load_market_data("last_nifty_spot")
        if raw is None:
            return None
        val = float(raw)
        return val if val > 0 else None
    except Exception as exc:  # noqa: BLE001 — diagnostic best-effort only
        logger.debug("LIVE_RECORDED_REFERENCE_READ_FAILED | %s", exc)
        return None


async def _rest_index_open(index: str, trade_date: _date) -> float | None:
    """Fetch the index history for trade_date and return the session-open price.

    Uses FyersHistoricalDataAdapter (the same read-only adapter the one-day
    replay uses). The reference is the OPEN of the first 09:15-or-later candle
    on the trade date — deterministic and independent of option prices.
    """
    spot = _SPOT_SYMBOL.get(index)
    if not spot:
        return None
    try:
        from app.adapters.fyers_adapter import FyersHistoricalDataAdapter
        adapter = FyersHistoricalDataAdapter()
        d = trade_date.isoformat()
        candles = await adapter.fetch_raw_candles(spot, "3", d, d)
    except Exception as exc:  # noqa: BLE001
        logger.debug("REST_INDEX_HISTORY_FETCH_FAILED | %s | %s", spot, exc)
        return None

    same_day = [c for c in (candles or []) if str(c.get("date", ""))[:10] == d]
    if not same_day:
        return None
    same_day.sort(key=lambda c: str(c.get("date", "")))
    try:
        open_px = float(same_day[0].get("open") or 0.0)
    except (TypeError, ValueError):
        return None
    return open_px if open_px > 0 else None


# ──────────────────────────────────────────────────────────────────────────────
# Expiry resolver (REPLAY-1A) — date-specific, NOT "today"
# ──────────────────────────────────────────────────────────────────────────────

def _expiry_candidates_for_date(
    all_expiries: list[_date],
    trade_date: _date,
    expiry_mode: str,
    custom_expiry: str | None = None,
) -> list[_date]:
    """Return the ordered provider expiries considered for this replay date."""
    mode = (expiry_mode or "").strip().upper()
    if mode == "CUSTOM":
        if not custom_expiry:
            return []
        try:
            return [_date.fromisoformat(custom_expiry.strip())]
        except ValueError:
            return []

    weeklies_all, monthlies_all = _classify_expiries(all_expiries)
    if mode in ("CURRENT_WEEKLY", "NEXT_WEEKLY"):
        return sorted(d for d in weeklies_all if d >= trade_date)
    if mode == "MONTHLY":
        return sorted(d for d in monthlies_all if d >= trade_date)
    return []


def resolve_expiry_for_date(
    index: str,
    trade_date: _date,
    expiry_mode: str = "CURRENT_WEEKLY",
    custom_expiry: str | None = None,
) -> tuple[_date | None, str | None]:
    """Resolve the option expiry that applied AS OF ``trade_date``.

    Returns (expiry_date, error_code). All weekly/monthly filtering anchors on
    ``trade_date`` (NOT the wall clock). If the active symbol master cannot
    represent the contract for that historical date, returns
    REPLAY_EXPIRY_UNAVAILABLE — never guesses a far/wrong expiry.
    """
    mode = (expiry_mode or "").strip().upper()
    valid_modes = {"CURRENT_WEEKLY", "NEXT_WEEKLY", "MONTHLY", "CUSTOM"}
    if mode not in valid_modes:
        return None, "INVALID_EXPIRY_MODE"

    if mode == "CUSTOM":
        if not custom_expiry:
            return None, "CUSTOM_EXPIRY_REQUIRED"
        try:
            return _date.fromisoformat(custom_expiry.strip()), None
        except ValueError:
            return None, "CUSTOM_EXPIRY_REQUIRED"

    all_expiries = sm.list_expiry_dates(index)
    if not all_expiries:
        return None, "REPLAY_EXPIRY_UNAVAILABLE"

    candidates = _expiry_candidates_for_date(all_expiries, trade_date, mode, custom_expiry)

    if mode == "CURRENT_WEEKLY":
        if not candidates:
            return None, "REPLAY_EXPIRY_UNAVAILABLE"
        cw = candidates[0]
        if (cw - trade_date).days > _WEEKLY_GAP_MAX_DAYS:
            # Proper weekly for this historical date already expired/dropped.
            return None, "REPLAY_EXPIRY_UNAVAILABLE"
        return cw, None

    if mode == "NEXT_WEEKLY":
        if len(candidates) < 2:
            return None, "REPLAY_EXPIRY_UNAVAILABLE"
        nw = candidates[1]
        if (candidates[0] - trade_date).days > _WEEKLY_GAP_MAX_DAYS:
            return None, "REPLAY_EXPIRY_UNAVAILABLE"
        return nw, None

    # MONTHLY — month's monthly for trade_date's month if not yet passed, else next.
    current_month_monthly = next(
        (d for d in candidates if d.year == trade_date.year and d.month == trade_date.month),
        None,
    )
    monthly = current_month_monthly or (candidates[0] if candidates else None)
    if monthly is None:
        return None, "REPLAY_EXPIRY_UNAVAILABLE"
    return monthly, None


# ──────────────────────────────────────────────────────────────────────────────
# Symbol build + validation (REPLAY-1C)
# ──────────────────────────────────────────────────────────────────────────────

def _validate_ladder(index: str, expiry: _date, ladder: list[LadderStrike]) -> tuple[int, int, list[str]]:
    """Build CE/PE symbols and validate each against the symbol master.

    Mutates the LadderStrike entries in place. Returns (found, total, missing)."""
    yy, mm, dd = expiry.year % 100, expiry.month, expiry.day
    found = 0
    total = 0
    missing: list[str] = []
    for s in ladder:
        leg_found = {"CE": False, "PE": False}
        for opt in ("CE", "PE"):
            full_sym = build_fyers_symbol(index, s.strike, opt, yy, mm, dd)
            lookup_key = full_sym.split(":", 1)[1] if ":" in full_sym else full_sym
            total += 1
            if sm.lookup(lookup_key) is not None:
                leg_found[opt] = True
                found += 1
            else:
                missing.append(full_sym)
            if opt == "CE":
                s.ce_symbol = full_sym
            else:
                s.pe_symbol = full_sym
        s.ce_found = leg_found["CE"]
        s.pe_found = leg_found["PE"]
        s.validation_status = "PASS" if (leg_found["CE"] and leg_found["PE"]) else "FAIL"
    return found, total, missing


# ──────────────────────────────────────────────────────────────────────────────
# Top-level resolver
# ──────────────────────────────────────────────────────────────────────────────

async def resolve_daily_moneyness(
    index: str,
    trade_date: _date,
    expiry_mode: str = "CURRENT_WEEKLY",
    reference_source: str = "REST_INDEX_QUOTE_HISTORY",
    manual_reference_price: float | None = None,
    atm_step: int | None = None,
    ladder_mode: str = "NIFTY_5",
    custom_expiry: str | None = None,
    allow_degraded: bool = False,
) -> DailyMoneynessResolution:
    """Resolve reference -> ATM -> S1-S5 ladder -> expiry -> CE/PE symbols for one date."""
    idx = (index or "").strip().upper()
    exchange = _INDEX_EXCHANGE.get(idx, "")
    mode = (expiry_mode or "").strip().upper()
    res = DailyMoneynessResolution(
        date=trade_date.isoformat(),
        index=idx,
        exchange=exchange,
        expiry_mode=mode,
        expiry_source="REQUEST_CUSTOM_EXPIRY" if mode == "CUSTOM" else _EXPIRY_SOURCE,
        expiry_anchored_on="custom_expiry" if mode == "CUSTOM" else _EXPIRY_ANCHORED_ON,
    )

    if idx not in _SUPPORTED_INDICES:
        res.error_code = "REPLAY_INDEX_NOT_SUPPORTED_IN_PHASE"
        res.error_message = f"{idx} is out of scope for this replay phase (NIFTY/NSE only)."
        return res

    # Symbol master is required for expiry resolution + symbol validation.
    ok, load_err = sm.ensure_loaded()
    if not ok:
        res.error_code = "SYMBOL_MASTER_MISSING"
        res.error_message = f"Symbol master not available: {load_err}"
        return res

    # ── Expiry (date-specific) ──────────────────────────────────────────────
    all_expiries = sm.list_expiry_dates(idx)
    res.available_expiries_considered = [
        d.isoformat()
        for d in _expiry_candidates_for_date(all_expiries, trade_date, mode, custom_expiry)
    ]
    expiry, exp_err = resolve_expiry_for_date(idx, trade_date, mode, custom_expiry)
    if exp_err is not None:
        res.error_code = exp_err
        res.error_message = f"Expiry resolution failed for {trade_date} ({expiry_mode})."
        return res
    res.expiry = expiry.isoformat()

    # ── Reference price ─────────────────────────────────────────────────────
    price, source, ref_err = await resolve_reference_price(
        idx, trade_date, reference_source, manual_reference_price,
    )
    if ref_err is not None:
        res.error_code = ref_err
        res.error_message = (
            f"Reference price unavailable for {trade_date} via {reference_source}."
        )
        return res
    res.reference_price = price
    res.reference_source = source

    # ── ATM + ladder ────────────────────────────────────────────────────────
    step = atm_step if (atm_step and atm_step > 0) else _DEFAULT_ATM_STEP.get(idx, 50)
    atm = _nearest_step_half_up(price, step)
    offsets = _ladder_offsets(atm)
    res.atm = atm
    res.atm_step = step
    res.ladder = [
        LadderStrike(label=lbl, role=role, strike=atm + off)
        for lbl, role, off in zip(_LABELS, _ROLES, offsets)
    ]

    # ── Symbol build + validation ───────────────────────────────────────────
    found, total, missing = _validate_ladder(idx, expiry, res.ladder)
    res.found_symbols = found
    res.total_symbols = total
    res.missing_symbols = missing

    if found == total:
        res.validation_status = "PASS"
    elif allow_degraded and found > 0:
        res.validation_status = "DEGRADED"
        res.warnings.append(
            f"PARTIAL_SYMBOLS_MISSING: {len(missing)}/{total} symbols missing "
            f"(allow_degraded=True — proceeding)."
        )
    else:
        res.validation_status = "FAIL"
        if found == 0:
            res.warnings.append("ALL_SYMBOLS_MISSING: no CE/PE symbols found in master.")
        else:
            res.warnings.append(
                f"PARTIAL_SYMBOLS_MISSING: {len(missing)}/{total} symbols missing."
            )
    return res
