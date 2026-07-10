"""
Read-only Auto Moneyness Strike Resolver + expiry resolver (S1/S2 preview).

Two endpoints, both READ-ONLY:

  GET /api/v1/broker/expiries?index=NIFTY
      Classifies the option expiries in the Fyers symbol master into
      currentWeekly / nextWeekly / monthly + availableExpiries.

  GET /api/v1/strategy/auto-strikes/preview?index=NIFTY&...
      Resolves that day's daily-moneyness strikes (S1..S5) around an ATM
      derived from a reference price, generates CE/PE Fyers symbols, and
      validates each against the symbol master.

NEITHER endpoint mutates anything. They do NOT:
  - start/stop/reload StrategyRunner
  - mutate StrategyConfig or write strategy_config_*.json
  - change WebSocket subscriptions
  - touch entry/exit/signal/indicator/P&L/MTM/Manual-QTP state
  - place broker orders
  - write to the DB or change schema

This is the preview/validation layer only. Applying resolved strikes to the
engine/config is explicitly OUT OF SCOPE for this task (future phase S4).
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter

import app.models.symbol_master as sm
from app.services.index_quote_freshness import (
    INDEX_QUOTE_STALE_SECONDS,
    evaluate_fyers_index_quote,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auto-strikes"])

_IST = ZoneInfo("Asia/Kolkata")

# Supported indices for this preview (mirrors IndexType but kept local to keep
# this route read-only and decoupled from engine enums where possible).
_SUPPORTED_INDICES: frozenset[str] = frozenset({"NIFTY", "BANKNIFTY", "SENSEX"})

# Fyers spot/index symbols used only for LIVE_QUOTE reference price.
_SPOT_SYMBOL: dict[str, str] = {
    "NIFTY": "NSE:NIFTY50-INDEX",
    "BANKNIFTY": "NSE:NIFTYBANK-INDEX",
    "SENSEX": "BSE:SENSEX-INDEX",
}

# Default ATM step per index (NIFTY = 50, the others = 100). The preview accepts
# an override via the atmStep query param.
_DEFAULT_ATM_STEP: dict[str, int] = {
    "NIFTY": 50,
    "BANKNIFTY": 100,
    "SENSEX": 100,
}

# ──────────────────────────────────────────────────────────────────────────────
# Helpers — pure functions (deterministic, no I/O)
# ──────────────────────────────────────────────────────────────────────────────

def _ist_today() -> date:
    return datetime.now(_IST).date()


def _nearest_step_half_up(reference: float, step: int) -> int:
    """Half-up rounding to the nearest `step`.

    Explicit floor((reference + step/2) / step) * step — NOT Python round(),
    which uses banker's rounding and would round 23325 -> 23300 (wrong).

    Examples (step=50):
      23324.99 -> 23300
      23325.00 -> 23350
      23340.00 -> 23350
      23350.00 -> 23350
      23374.99 -> 23350
      23375.00 -> 23400
    """
    return int(math.floor((reference + step / 2.0) / step) * step)


def _ladder_offsets(atm: int) -> list[int]:
    """Approved NIFTY moneyness ladder relative to ATM.

    ATM ends in 50:  [-150, -50, 0, +50, +150]
    ATM ends in 00:  [-200, -100, 0, +100, +200]

    S1=ITM2, S2=ITM1, S3=ATM, S4=OTM1, S5=OTM2.
    """
    if atm % 100 == 50:
        return [-150, -50, 0, 50, 150]
    return [-200, -100, 0, 100, 200]


# Structurally monthly-only indices (FYERS-confirmed; mirrors the refresh
# script constant). Missing weeklies here is expected, never staleness.
_MONTHLY_ONLY_INDICES = {"BANKNIFTY"}

_LABELS = ["S1", "S2", "S3", "S4", "S5"]
_ROLES = ["ITM2", "ITM1", "ATM", "OTM1", "OTM2"]


def _classify_expiries(all_expiries: list[date]) -> tuple[set[date], set[date]]:
    """Split expiry dates into (weeklies, monthlies).

    Monthly = the latest expiry within its (year, month). All earlier expiries
    in that month are weeklies. This matches the Fyers monthly convention
    (last weekly of the month becomes the monthly contract). Classification is
    done over the full master set (past + future) so labels stay correct even
    when an earlier expiry in the month has already passed.
    """
    by_month: dict[tuple[int, int], list[date]] = {}
    for d in all_expiries:
        by_month.setdefault((d.year, d.month), []).append(d)
    monthlies = {max(group) for group in by_month.values()}
    weeklies = {d for d in all_expiries if d not in monthlies}
    return weeklies, monthlies


def _err(code: str, message: str, http_status: int = 200, **extra: Any) -> dict[str, Any]:
    """Structured error envelope. We return HTTP 200 with status=error so the
    frontend always receives the machine-readable error code (no silent
    fallback, no guessed values)."""
    payload = {"status": "error", "errorCode": code, "message": message}
    if extra:
        payload.update(extra)
    return payload


def _master_status(ok: bool, load_err: str | None) -> str:
    if ok:
        return "LOADED"
    if load_err and "NOT_FOUND" in load_err:
        return "MISSING"
    return "ERROR"


# ──────────────────────────────────────────────────────────────────────────────
# PART A — Expiry resolver
# ──────────────────────────────────────────────────────────────────────────────

@router.get("/api/v1/broker/expiries")
async def broker_expiries(index: str = "NIFTY") -> dict[str, Any]:
    idx = (index or "").strip().upper()
    if idx not in _SUPPORTED_INDICES:
        return _err("UNSUPPORTED_INDEX", f"Unsupported index: {index}", supported=sorted(_SUPPORTED_INDICES))

    ok, load_err = sm.ensure_loaded()
    info = sm.master_info()
    master_status = _master_status(ok, load_err)
    if not ok:
        return _err(
            "SYMBOL_MASTER_MISSING",
            f"Symbol master not available: {load_err}",
            masterStatus=master_status,
            masterInfo=info,
        )

    all_expiries = sm.list_expiry_dates(idx)
    if not all_expiries:
        return _err(
            "NO_EXPIRY_AVAILABLE",
            f"No option expiries found in symbol master for {idx}.",
            masterStatus=master_status,
            masterInfo=info,
        )

    today = _ist_today()
    weeklies_all, monthlies_all = _classify_expiries(all_expiries)

    future = sorted(d for d in all_expiries if d >= today)
    warnings: list[str] = []

    # currentWeekly: nearest expiry >= today (trading-expiry semantics, EXP-ROLL).
    # In the monthly-expiry week this is the monthly contract itself — consistent
    # with _resolve_expiry so the preview and this display can never disagree.
    current_weekly = future[0] if future else None
    next_weekly = future[1] if len(future) > 1 else None
    if current_weekly is None:
        warnings.append("NO_FUTURE_WEEKLY: no expiry >= today in master.")
    elif next_weekly is None:
        warnings.append("NO_NEXT_WEEKLY: only one future expiry available.")
    # Stale-master guard (EXP-ROLL follow-up): with nearest-expiry semantics a
    # stale master (all weeklies expired, monthlies surviving) would silently
    # serve a far monthly as "current weekly". Surface it loudly instead.
    # BANKNIFTY is structurally monthly-only — expected, not staleness.
    _future_weekly_contracts = sorted(d for d in weeklies_all if d >= today)
    if idx not in _MONTHLY_ONLY_INDICES and future and not _future_weekly_contracts:
        warnings.append(
            "STALE_MASTER_SUSPECTED: no weekly contracts >= today in master — "
            "currentWeekly is falling back to a monthly. Auto-refresh triggered "
            "(SM-AUTO); if it cannot run (engine running / download failed) refresh "
            "manually: scripts/monthly_refresh_symbol_master.py --replace-active."
        )
        # SM-AUTO — self-heal: kick the guarded, throttled background refresh so a
        # long-running backend repairs itself the moment the popup surfaces this.
        # Never blocks this response; never swaps the master while an engine runs.
        from app.services.symbol_master_autorefresh import kick_background_refresh
        kick_background_refresh("EXPIRIES_ENDPOINT")

    # monthly: current-month monthly if not passed, else next available monthly.
    future_monthlies = sorted(d for d in monthlies_all if d >= today)
    current_month_monthly = next(
        (d for d in future_monthlies if d.year == today.year and d.month == today.month),
        None,
    )
    monthly = current_month_monthly or (future_monthlies[0] if future_monthlies else None)
    if monthly is None:
        warnings.append("NO_FUTURE_MONTHLY: monthly expiry could not be inferred (returned null).")
    elif current_month_monthly is None:
        warnings.append(
            "CURRENT_MONTH_MONTHLY_PASSED: current-month monthly expired; returning next monthly."
        )

    return {
        "status": "success",
        "data": {
            "index": idx,
            "source": "SYMBOL_MASTER",
            "masterStatus": master_status,
            "rowCount": info.get("rowCount"),
            "defaultExpiryMode": "CURRENT_WEEKLY",
            "availableExpiries": [d.isoformat() for d in future],
            "currentWeekly": current_weekly.isoformat() if current_weekly else None,
            "nextWeekly": next_weekly.isoformat() if next_weekly else None,
            "monthly": monthly.isoformat() if monthly else None,
            "warnings": warnings,
        },
    }


# ──────────────────────────────────────────────────────────────────────────────
# Reference price resolution (preview only)
# ──────────────────────────────────────────────────────────────────────────────

def _resolve_reference_price(
    idx: str,
    reference_mode: str,
    manual_reference_price: float | None,
    reference_time: str,
    session_eligible: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return (reference_dict, error_dict). Exactly one is non-None."""
    mode = (reference_mode or "").strip().upper()

    if mode == "MANUAL":
        if manual_reference_price is None or manual_reference_price <= 0:
            return None, _err(
                "REFERENCE_PRICE_UNAVAILABLE",
                "referenceMode=MANUAL requires a positive manualReferencePrice.",
            )
        return {
            "mode": "MANUAL",
            "price": float(manual_reference_price),
            "referenceTime": reference_time,
            "source": "MANUAL_TEST",
        }, None

    if mode == "LIVE_QUOTE":
        spot_symbol = _SPOT_SYMBOL.get(idx)
        if not spot_symbol:
            return None, _err("UNSUPPORTED_INDEX", f"No spot symbol mapping for {idx}.")
        try:
            from app.models.fyers_model import fetch_quotes
            resp = fetch_quotes([spot_symbol], use_cache=False)
            observed_at = datetime.now(_IST) if resp is not None else None
        except Exception as exc:  # broker/client failure
            return None, _err(
                "REFERENCE_PRICE_UNAVAILABLE",
                f"LIVE_QUOTE fetch failed for {spot_symbol}: {exc}",
            )

        decision = evaluate_fyers_index_quote(
            resp,
            spot_symbol,
            observed_at,
            session_eligible,
        )
        quote = decision["quote"]
        if not decision["ok"]:
            unavailable_codes = {
                "QUOTE_RESPONSE_INVALID",
                "QUOTE_SYMBOL_MISSING",
                "QUOTE_LTP_INVALID",
                "QUOTE_OBSERVED_AT_MISSING",
            }
            error_code = (
                "REFERENCE_PRICE_UNAVAILABLE"
                if decision["errorCode"] in unavailable_codes
                else "REFERENCE_PRICE_STALE"
            )
            return None, _err(
                error_code,
                decision["message"] or f"Live quote freshness could not be proven for {spot_symbol}.",
                ageSeconds=quote["ageSec"],
                staleThresholdSeconds=INDEX_QUOTE_STALE_SECONDS,
            )

        return {
            "mode": "LIVE_QUOTE",
            "price": quote["ltp"],
            "referenceTime": reference_time,
            "source": f"FYERS_QUOTE:{spot_symbol}",
            "ageSeconds": quote["ageSec"],
            "referenceFresh": quote["fresh"],
            "quoteTime": quote["quoteTime"],
            "quoteTimeSource": quote["quoteTimeSource"],
            "providerTime": quote["providerTime"],
            "providerTimeUsable": quote["providerTimeUsable"],
        }, None

    return None, _err(
        "REFERENCE_PRICE_UNAVAILABLE",
        f"Unsupported referenceMode: {reference_mode} (expected LIVE_QUOTE or MANUAL).",
    )


def _resolve_expiry(
    idx: str,
    expiry_mode: str,
    custom_expiry: str | None,
) -> tuple[date | None, dict[str, Any] | None]:
    """Return (expiry_date, error_dict). Exactly one is non-None."""
    mode = (expiry_mode or "").strip().upper()
    valid_modes = {"CURRENT_WEEKLY", "NEXT_WEEKLY", "MONTHLY", "CUSTOM"}
    if mode not in valid_modes:
        return None, _err(
            "INVALID_EXPIRY_MODE",
            f"Unsupported expiryMode: {expiry_mode}.",
            validModes=sorted(valid_modes),
        )

    if mode == "CUSTOM":
        if not custom_expiry:
            return None, _err("CUSTOM_EXPIRY_REQUIRED", "expiryMode=CUSTOM requires customExpiry (YYYY-MM-DD).")
        try:
            return date.fromisoformat(custom_expiry.strip()), None
        except ValueError:
            return None, _err("CUSTOM_EXPIRY_REQUIRED", f"customExpiry not a valid YYYY-MM-DD date: {custom_expiry}.")

    all_expiries = sm.list_expiry_dates(idx)
    if not all_expiries:
        return None, _err("NO_EXPIRY_AVAILABLE", f"No option expiries in symbol master for {idx}.")

    today = _ist_today()
    _, monthlies_all = _classify_expiries(all_expiries)
    future_monthlies = sorted(d for d in monthlies_all if d >= today)
    # Trading-expiry semantics (EXP-ROLL, 2026-07-08): CURRENT_WEEKLY means "the
    # expiry an intraday weekly trader trades TODAY" = the NEAREST future expiry.
    # In the monthly-expiry week the nearest expiry IS the monthly contract (NSE
    # lists no separate weekly that week), so the monthly is auto-selected —
    # previously this skipped ahead to next month's first weekly. Also fixes
    # monthly-only indices (BANKNIFTY), which previously errored here.
    future_all = sorted(d for d in all_expiries if d >= today)

    if mode == "CURRENT_WEEKLY":
        if not future_all:
            return None, _err("NO_EXPIRY_AVAILABLE", f"No expiry >= today for {idx}.")
        return future_all[0], None

    if mode == "NEXT_WEEKLY":
        if len(future_all) < 2:
            return None, _err("NO_EXPIRY_AVAILABLE", f"No next expiry available for {idx}.")
        return future_all[1], None

    # MONTHLY
    current_month_monthly = next(
        (d for d in future_monthlies if d.year == today.year and d.month == today.month),
        None,
    )
    monthly = current_month_monthly or (future_monthlies[0] if future_monthlies else None)
    if monthly is None:
        return None, _err("NO_EXPIRY_AVAILABLE", f"No monthly expiry could be inferred for {idx}.")
    return monthly, None


# ──────────────────────────────────────────────────────────────────────────────
# MC3 — Session/holiday eligibility (reuses MC1/MC2 market_session; no duplication)
# ──────────────────────────────────────────────────────────────────────────────

def _session_eligibility(
    idx: str, reference_mode: str, at_dt: datetime | None
) -> tuple[dict[str, Any], str | None]:
    """Build the read-only sessionEligibility block + a LIVE_QUOTE block code.

    Returns (eligibility_dict, live_block_code). live_block_code is non-None only
    when referenceMode=LIVE_QUOTE must be hard-blocked (session/holiday/source).
    MANUAL is never hard-blocked here — it only accrues advisory warnings.
    """
    import app.models.market_session as msession

    ses = msession.compute_session_state(idx, at_dt)  # index already validated
    state = ses["sessionState"]
    caps = ses["capabilities"]
    is_holiday = ses["isHoliday"]
    hss = ses["holidaySourceStatus"]
    mode = (reference_mode or "").strip().upper()
    warnings: list[str] = list(ses["warnings"])  # carries BSE_HOLIDAY_CALENDAR_MISSING

    in_ref_window = state in ("PRE_OPEN_REFERENCE", "NORMAL_OPEN")
    session_eligible = (
        in_ref_window
        and is_holiday is not True
        and hss == "AVAILABLE"
        and bool(caps["autoStrikeReferenceAllowed"])
    )

    # Reason code (also drives advisory warnings + LIVE block).
    if is_holiday is True:
        reason = "EXCHANGE_HOLIDAY"
    elif hss != "AVAILABLE":
        reason = "HOLIDAY_SOURCE_UNAVAILABLE"
    elif state == "CLOSED":
        reason = "MARKET_CLOSED_FOR_REFERENCE"
    elif state == "PRE_OPEN_COLLECTION":
        reason = "PRE_OPEN_REFERENCE_NOT_STARTED"
    elif state == "POST_CLOSE":
        reason = "POST_CLOSE_REFERENCE_BLOCKED"
    elif state == "PRE_OPEN_REFERENCE":
        reason = "PRE_OPEN_REFERENCE_WINDOW"
    elif state == "NORMAL_OPEN":
        reason = "NORMAL_OPEN"
    else:
        reason = state

    # Advisory warnings (informational for both modes; MANUAL is not blocked).
    if is_holiday is True:
        warnings.append("EXCHANGE_HOLIDAY")
    if hss != "AVAILABLE":
        warnings.append("HOLIDAY_SOURCE_UNAVAILABLE")
    if state == "CLOSED":
        warnings.append("MARKET_CLOSED_FOR_REFERENCE")
    elif state == "PRE_OPEN_COLLECTION":
        warnings.append("PRE_OPEN_REFERENCE_NOT_STARTED")
    elif state == "POST_CLOSE":
        warnings.append("POST_CLOSE_REFERENCE_BLOCKED")
    if not session_eligible:
        warnings.append("MANUAL_REFERENCE_OUTSIDE_REFERENCE_WINDOW")

    # LIVE_QUOTE hard-block code (None = proceed to quote fetch).
    live_block: str | None = None
    if mode == "LIVE_QUOTE":
        if is_holiday is True:
            live_block = "EXCHANGE_HOLIDAY"
        elif hss != "AVAILABLE":
            live_block = "HOLIDAY_SOURCE_UNAVAILABLE"
        elif not session_eligible:
            live_block = "AUTO_STRIKE_REFERENCE_NOT_ALLOWED"

    elig = {
        "index": idx,
        "exchange": ses["exchange"],
        "sessionState": state,
        "isHoliday": is_holiday,
        "holidaySourceStatus": hss,
        "autoStrikeReferenceAllowed": caps["autoStrikeReferenceAllowed"],
        "strategyEntryAllowed": caps["strategyEntryAllowed"],
        "openAnchorAllowed": caps["openAnchorAllowed"],
        "referenceMode": mode,
        "referenceAllowed": session_eligible,
        "reason": reason,
        "warnings": sorted(set(warnings)),
    }
    return elig, live_block


# ──────────────────────────────────────────────────────────────────────────────
# PART B — Auto strike resolver preview
# ──────────────────────────────────────────────────────────────────────────────

@router.get("/api/v1/strategy/auto-strikes/preview")
async def auto_strikes_preview(
    index: str = "NIFTY",
    expiryMode: str = "CURRENT_WEEKLY",
    customExpiry: str | None = None,
    referenceMode: str = "MANUAL",
    manualReferencePrice: float | None = None,
    referenceTime: str = "09:08",
    atmStep: int | None = None,
    ladderMode: str = "NIFTY_50_ATM_100_LADDER",
    at: str | None = None,
) -> dict[str, Any]:
    idx = (index or "").strip().upper()
    if idx not in _SUPPORTED_INDICES:
        return _err("UNSUPPORTED_INDEX", f"Unsupported index: {index}", supported=sorted(_SUPPORTED_INDICES))

    # ── Optional dry-test timestamp (affects session eligibility ONLY) ────────
    at_dt: datetime | None = None
    if at:
        try:
            at_dt = datetime.fromisoformat(at)
        except ValueError:
            return _err("INVALID_AT_TIMESTAMP", f"`at` is not a valid ISO-8601 timestamp: {at}")

    # ── Session/holiday eligibility (MC3, read-only) ──────────────────────────
    session_elig, live_block = _session_eligibility(idx, referenceMode, at_dt)

    # ── Master must be loaded for symbol validation + expiry resolution ───────
    ok, load_err = sm.ensure_loaded()
    info = sm.master_info()
    master_status = _master_status(ok, load_err)
    if not ok:
        return _err(
            "SYMBOL_MASTER_MISSING",
            f"Symbol master not available: {load_err}",
            masterStatus=master_status,
            masterInfo=info,
            sessionEligibility=session_elig,
        )

    warnings: list[str] = []

    # ── Resolve expiry ────────────────────────────────────────────────────────
    expiry_date, expiry_err = _resolve_expiry(idx, expiryMode, customExpiry)
    if expiry_err is not None:
        expiry_err["masterStatus"] = master_status
        expiry_err["sessionEligibility"] = session_elig
        return expiry_err

    # ── LIVE_QUOTE session/holiday hard-block (MC3, before quote fetch) ───────
    if live_block is not None:
        _msg = {
            "EXCHANGE_HOLIDAY": "Exchange holiday — LIVE_QUOTE auto-strike reference is not allowed.",
            "HOLIDAY_SOURCE_UNAVAILABLE": "Holiday calendar unavailable for this exchange — "
                                          "LIVE_QUOTE reference cannot be confirmed safe.",
            "AUTO_STRIKE_REFERENCE_NOT_ALLOWED": "Auto-strike reference is not allowed in the current "
                                                 "session window (LIVE_QUOTE).",
        }.get(live_block, "LIVE_QUOTE reference not allowed in the current session.")
        return _err(
            live_block, _msg,
            masterStatus=master_status,
            expiry=expiry_date.isoformat() if expiry_date else None,
            sessionEligibility=session_elig,
        )

    # ── Resolve reference price ───────────────────────────────────────────────
    reference, ref_err = _resolve_reference_price(
        idx,
        referenceMode,
        manualReferencePrice,
        referenceTime,
        bool(session_elig["referenceAllowed"]),
    )
    if ref_err is not None:
        ref_err["masterStatus"] = master_status
        ref_err["expiry"] = expiry_date.isoformat() if expiry_date else None
        ref_err["sessionEligibility"] = session_elig
        return ref_err

    # ── ATM + ladder ──────────────────────────────────────────────────────────
    step = atmStep if (atmStep and atmStep > 0) else _DEFAULT_ATM_STEP.get(idx, 50)
    reference_price = reference["price"]
    atm_strike = _nearest_step_half_up(reference_price, step)
    offsets = _ladder_offsets(atm_strike)
    strikes = [atm_strike + o for o in offsets]

    # ── Generate + validate CE/PE symbols ─────────────────────────────────────
    from app.strategy.data_engine import build_fyers_symbol

    expiry_yy = expiry_date.year % 100
    expiry_mm = expiry_date.month
    expiry_dd = expiry_date.day

    resolved: list[dict[str, Any]] = []
    missing: list[str] = []
    found_count = 0
    total_symbols = 0

    for label, role, strike in zip(_LABELS, _ROLES, strikes):
        entry: dict[str, Any] = {
            "label": label,
            "role": role,
            "strike": strike,
            "ceSymbol": None,
            "peSymbol": None,
            "ceFound": False,
            "peFound": False,
            "lotSize": None,
            "tickSize": None,
            "expiryInMaster": None,
            "validationStatus": "FAIL",
        }
        leg_found = {"CE": False, "PE": False}
        for opt in ("CE", "PE"):
            full_sym = build_fyers_symbol(idx, strike, opt, expiry_yy, expiry_mm, expiry_dd)
            entry[f"{opt.lower()}Symbol"] = full_sym
            lookup_key = full_sym.split(":", 1)[1] if ":" in full_sym else full_sym
            total_symbols += 1
            master_row = sm.lookup(lookup_key)
            if master_row is not None:
                leg_found[opt] = True
                found_count += 1
                entry[f"{opt.lower()}Found"] = True
                # lotSize/tickSize/expiryInMaster come from whichever leg is found
                if entry["lotSize"] is None:
                    entry["lotSize"] = master_row.lot_size
                    entry["tickSize"] = master_row.tick_size
                    entry["expiryInMaster"] = master_row.expiry
            else:
                missing.append(full_sym)

        entry["validationStatus"] = "PASS" if (leg_found["CE"] and leg_found["PE"]) else "FAIL"
        resolved.append(entry)

    if found_count == total_symbols:
        overall = "PASS"
    elif found_count == 0:
        overall = "FAIL"
        warnings.append("ALL_SYMBOLS_MISSING: no generated CE/PE symbols found in master — check expiry/strikes.")
    else:
        overall = "FAIL"
        warnings.append(f"PARTIAL_SYMBOLS_MISSING: {len(missing)} of {total_symbols} symbols not found in master.")

    return {
        "status": "success",
        "data": {
            "index": idx,
            "mode": "AUTO_MONEYNESS",
            "expiryMode": expiryMode.strip().upper(),
            "expiry": expiry_date.isoformat(),
            "reference": reference,
            "atmRule": {
                "atmStep": step,
                "rounding": "HALF_UP",
                "atmStrike": atm_strike,
            },
            "ladderRule": ladderMode,
            "resolvedStrikes": resolved,
            "validation": {
                "totalSymbols": total_symbols,
                "foundSymbols": found_count,
                "missingSymbols": missing,
                "status": overall,
            },
            "masterStatus": master_status,
            "sessionEligibility": session_elig,
            "warnings": warnings,
        },
    }
