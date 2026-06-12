"""Daily broker readiness check — 08:30 IST cron (BR-DAILY).

Two independent checks with one combined operator verdict:

  check_zerodha_instruments()  — instruments master health for LIVE-6B
                                 (refresh via the EXISTING refresh script only
                                  when missing/empty/stale/resolver-fails)
  check_fyers_symbol_data()    — FYERS token/quote/history readiness for
                                 market data + future QTP/manual live

HARD GUARANTEES:
  - Read-only against brokers except the guarded Zerodha master download
    (public CSV dump endpoint — no order API exists in this file).
  - NEVER auto-logins. Expired FYERS token => FYERS_RELOGIN_REQUIRED.
  - NEVER logs tokens/secrets/API keys (asserted by tests).
  - No LIVE enablement, no submit/cancel/modify, no StrategyRunner change.

Exit codes:
  0 = all required checks pass (warnings allowed)
  1 = Zerodha master missing/stale and refresh failed (LIVE-6B blocked)
  2 = FYERS not ready (includes FYERS_RELOGIN_REQUIRED before daily login —
      expected operator action, not a code failure)
  3 = both failed
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

# Bootstrap pythonbackend/ onto sys.path (script lives in scripts/).
_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

_IST = ZoneInfo("Asia/Kolkata")

LOGS_DIR = Path(_BACKEND_ROOT) / "logs"
LOG_ZERODHA = LOGS_DIR / "zerodha_instruments_refresh.log"
LOG_FYERS = LOGS_DIR / "fyers_symbol_data_health.log"
LOG_COMBINED = LOGS_DIR / "broker_readiness_daily.log"

STALE_AGE_DAYS = 7

# Operator-action / status codes
FYERS_RELOGIN_REQUIRED = "FYERS_RELOGIN_REQUIRED"
FYERS_HISTORY_PERMISSION_MISSING = "FYERS_HISTORY_PERMISSION_MISSING"
FYERS_SYMBOL_REFRESH_NOT_FOUND = "FYERS_SYMBOL_REFRESH_NOT_FOUND"

# FYERS auth-ish error codes/text (token invalid/expired => relogin, never auto)
_FYERS_AUTH_CODES = {-15, -16, -17}
_FYERS_HISTORY_PERMISSION_CODE = -403


def _now_ist() -> datetime:
    return datetime.now(_IST)


def _log(logfile: Path, record: dict[str, Any]) -> None:
    """Append one JSON line. Creates logs dir. Never raises into the check."""
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        record = {"timestamp_ist": _now_ist().isoformat(), **record}
        with open(logfile, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, default=str) + "\n")
        with open(LOG_COMBINED, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, default=str) + "\n")
    except Exception as e:  # logging must never kill the check
        print(f"LOG_WRITE_FAILED: {e!r}", file=sys.stderr)


# ─────────────────────────── Zerodha instruments ───────────────────────────

def _master_path() -> Path:
    from app.adapters.zerodha_resolver import DEFAULT_MASTER_PATH
    return Path(DEFAULT_MASTER_PATH)


def _nearest_future_expiries(rows: list[dict[str, Any]], name: str,
                             segment_prefix: str, today: date) -> list[str]:
    out = sorted({
        str(r.get("expiry"))
        for r in rows
        if r.get("name") == name
        and str(r.get("segment", "")).startswith(segment_prefix)
        and str(r.get("expiry", "")) >= today.isoformat()
    })
    return out[:2]


def _resolve_one(rows_path: Path, name: str, expiry_iso: str,
                 today: date) -> dict[str, Any]:
    """Resolve an ATM-ish contract for (name, expiry) via the real resolver."""
    from app.adapters.instruments import CanonicalInstrument, Segment
    from app.adapters.zerodha_resolver import (
        ZerodhaResolutionError, load_instruments, resolve_zerodha_instrument,
    )
    exchange = "BSE" if name == "SENSEX" else "NSE"
    # pick any real strike for that expiry from the master (median-ish)
    rows = load_instruments(rows_path)
    strikes = sorted({
        float(r["strike"]) for r in rows
        if r.get("name") == name and str(r.get("expiry")) == expiry_iso
        and r.get("instrument_type") == "CE" and r.get("strike")
    })
    if not strikes:
        return {"resolve_status": "NO_STRIKES_FOR_EXPIRY", "ok": False}
    strike = strikes[len(strikes) // 2]
    y, m, d = (int(x) for x in expiry_iso.split("-"))
    canonical = CanonicalInstrument(
        exchange=exchange, underlying=name, segment=Segment.OPTIDX.value,
        expiry=date(y, m, d), strike=strike, option_type="CE",
    )
    try:
        ref = resolve_zerodha_instrument(canonical, rows_path)
    except ZerodhaResolutionError as exc:
        return {"resolve_status": f"FAIL:{exc.code}", "ok": False,
                "strike": strike}
    return {
        "resolve_status": "PASS", "ok": True, "strike": strike,
        "tradingsymbol_or_provider_symbol": ref.tradingsymbol,
        "instrument_token_present": bool(ref.instrument_token),
        "lot_size": ref.lot_size, "tick_size": ref.tick_size,
    }


def _default_zerodha_refresh() -> dict[str, Any]:
    """Run the EXISTING refresh script's functions (no new downloader)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "refresh_zerodha_instruments",
        os.path.join(_HERE, "refresh_zerodha_instruments.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    api_key, access_token, source = mod.load_zerodha_instrument_refresh_credentials()
    res = mod.refresh_instruments(api_key=api_key, access_token=access_token)
    return {"status": res.get("status", "OK"), "source": source}


def check_zerodha_instruments(
    *,
    master_path: Path | None = None,
    refresh_fn: Callable[[], dict[str, Any]] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Returns {"ok": bool, "operator_action_required": str|None, ...}."""
    path = Path(master_path) if master_path else _master_path()
    refresh = refresh_fn or _default_zerodha_refresh
    today = today or _now_ist().date()

    result: dict[str, Any] = {
        "broker": "ZERODHA", "event": "INSTRUMENTS_CHECK",
        "file_exists": path.exists(), "refresh_attempted": False,
        "refresh_status": None, "operator_action_required": None,
    }

    def _validate() -> tuple[bool, str]:
        if not path.exists():
            return False, "FILE_MISSING"
        size = path.stat().st_size
        if size == 0:
            return False, "FILE_EMPTY"
        age_h = (datetime.now().timestamp() - path.stat().st_mtime) / 3600.0
        result["file_age_hours"] = round(age_h, 1)
        if age_h > STALE_AGE_DAYS * 24:
            return False, f"FILE_STALE_{STALE_AGE_DAYS}D"
        from app.adapters.zerodha_resolver import load_instruments
        rows = load_instruments(path)
        result["row_count"] = len(rows)
        result["option_count"] = sum(
            1 for r in rows if str(r.get("segment", "")).endswith("-OPT"))
        for name, seg in (("NIFTY", "NFO"), ("BANKNIFTY", "NFO")):
            expiries = _nearest_future_expiries(rows, name, seg, today)
            if not expiries:
                return False, f"{name}_NO_FUTURE_EXPIRY"  # expiry rollover gap
            r = _resolve_one(path, name, expiries[0], today)
            result[f"{name.lower()}_resolver"] = r
            result.update({k: r[k] for k in
                           ("lot_size", "tick_size", "instrument_token_present")
                           if k in r})
            if not r["ok"]:
                return False, f"{name}_RESOLVER_FAIL"
            if not r.get("instrument_token_present"):
                return False, f"{name}_TOKEN_MISSING"
            if not r.get("lot_size"):
                return False, f"{name}_LOT_SIZE_MISSING"
            if not r.get("tick_size"):
                return False, f"{name}_TICK_SIZE_MISSING"
        # SENSEX/BFO presence — informational only (BFO support optional)
        sensex = _nearest_future_expiries(rows, "SENSEX", "BFO", today)
        result["sensex_bfo_present"] = bool(sensex)
        return True, "OK"

    ok, reason = _validate()
    result["status"] = "PASS" if ok else "FAIL"
    result["reason"] = reason
    if not ok:
        # refresh only on the documented conditions — _validate() only
        # returns those reasons, so any failure here is refresh-eligible.
        result["refresh_attempted"] = True
        try:
            r = refresh()
            result["refresh_status"] = r.get("status", "OK")
        except Exception as exc:
            result["refresh_status"] = f"REFRESH_FAILED:{type(exc).__name__}"
            result["operator_action_required"] = "ZERODHA_MASTER_REFRESH_FAILED"
            result["ok"] = False
            _log(LOG_ZERODHA, result)
            return result
        ok2, reason2 = _validate()
        result["status"] = "PASS_AFTER_REFRESH" if ok2 else "FAIL"
        result["reason"] = reason2 if not ok2 else f"REFRESHED:{reason}"
        if not ok2:
            result["operator_action_required"] = "ZERODHA_MASTER_INVALID_AFTER_REFRESH"
        result["ok"] = ok2
        _log(LOG_ZERODHA, result)
        return result

    result["ok"] = True
    _log(LOG_ZERODHA, result)
    return result


# ───────────────────────────── FYERS readiness ─────────────────────────────

def _default_fyers_quote(symbols: list[str]) -> Any:
    from app.models import fyers_model
    fyers_model.load_token()
    return fyers_model.fetch_quotes(symbols, use_cache=False)


def _default_fyers_history(symbol: str, range_from: str, range_to: str) -> Any:
    """Raw FYERS history call so error codes (-403 etc.) stay visible."""
    from app.models import fyers_model
    fyers = fyers_model.get_fyers_instance()
    if not fyers:
        return {"s": "error", "code": "NO_INSTANCE", "message": "no fyers instance"}
    return fyers.history({
        "symbol": symbol, "resolution": "3", "date_format": "1",
        "range_from": range_from, "range_to": range_to, "cont_flag": "1",
    })


def _default_fyers_token_loaded() -> bool:
    from app.models import fyers_model
    fyers_model.load_token()
    return fyers_model._access_token is not None


def _default_registry_has_fyers() -> bool:
    from app.services.broker_registry import list_accounts
    return any((a.get("broker") or "").upper() == "FYERS" and a.get("enabled")
               for a in list_accounts())


def _is_auth_error(resp: Any) -> bool:
    if not isinstance(resp, dict):
        return False
    code = resp.get("code")
    msg = str(resp.get("message", "")).lower()
    try:
        if int(code) in _FYERS_AUTH_CODES:
            return True
    except (TypeError, ValueError):
        pass
    return "expired" in msg or "invalid token" in msg or "could not authenticate" in msg


def check_fyers_symbol_data(
    *,
    quote_fn: Callable[[list[str]], Any] | None = None,
    history_fn: Callable[[str, str, str], Any] | None = None,
    token_loaded_fn: Callable[[], bool] | None = None,
    registry_fn: Callable[[], bool] | None = None,
    master_path: Path | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    quote = quote_fn or _default_fyers_quote
    history = history_fn or _default_fyers_history
    token_loaded = token_loaded_fn or _default_fyers_token_loaded
    has_registry = registry_fn or _default_registry_has_fyers
    today = today or _now_ist().date()

    result: dict[str, Any] = {
        "broker": "FYERS", "event": "SYMBOL_DATA_CHECK",
        "operator_action_required": None, "warnings": [],
    }

    # 1. registry account
    try:
        result["registry_account"] = bool(has_registry())
    except Exception as exc:
        result["registry_account"] = False
        result["warnings"].append(f"REGISTRY_READ_ERROR:{type(exc).__name__}")

    # 2. token present (validity proven by the quote call below)
    if not token_loaded():
        result.update(status="FAIL", reason=FYERS_RELOGIN_REQUIRED,
                      operator_action_required=FYERS_RELOGIN_REQUIRED, ok=False)
        _log(LOG_FYERS, result)
        return result

    # 3. candidate symbols: nearest future NIFTY expiry from the Zerodha
    #    master (same NSE expiry calendar; single source of expiry truth).
    from app.adapters.zerodha_resolver import load_instruments
    from app.strategy.data_engine import build_fyers_symbol
    rows = load_instruments(master_path) if master_path else load_instruments()
    checks: list[tuple[str, str, float, str]] = []  # (name, expiry, strike, sym)
    for name in ("NIFTY", "BANKNIFTY", "SENSEX"):
        seg = "BFO" if name == "SENSEX" else "NFO"
        expiries = _nearest_future_expiries(rows, name, seg, today)
        if not expiries:
            result["warnings"].append(f"{name}_NO_FUTURE_EXPIRY_IN_MASTER")
            continue
        strikes = sorted({
            float(r["strike"]) for r in rows
            if r.get("name") == name and str(r.get("expiry")) == expiries[0]
            and r.get("instrument_type") == "CE" and r.get("strike")})
        if not strikes:
            result["warnings"].append(f"{name}_NO_STRIKES")
            continue
        strike = strikes[len(strikes) // 2]
        y, m, d = (int(x) for x in expiries[0].split("-"))
        for ot in ("CE", "PE"):
            checks.append((name, expiries[0], strike,
                           build_fyers_symbol(name, strike, ot, y % 100, m, d)))

    nifty_syms = [c[3] for c in checks if c[0] == "NIFTY"]
    if not nifty_syms:
        result.update(status="FAIL", reason="NIFTY_SYMBOLS_UNRESOLVED", ok=False,
                      operator_action_required="CHECK_INSTRUMENT_MASTERS")
        _log(LOG_FYERS, result)
        return result
    result["underlying"] = "NIFTY"
    result["expiry"] = next(c[1] for c in checks if c[0] == "NIFTY")
    result["strike"] = next(c[2] for c in checks if c[0] == "NIFTY")
    result["tradingsymbol_or_provider_symbol"] = nifty_syms

    # 4. quote check (all built symbols in one call)
    all_syms = [c[3] for c in checks]
    resp = quote(all_syms)
    if resp is None or not isinstance(resp, dict):
        result.update(status="FAIL", reason="FYERS_QUOTE_NULL", quote_status="NULL",
                      ok=False, operator_action_required="CHECK_FYERS_SERVICE")
        _log(LOG_FYERS, result)
        return result
    if resp.get("s") != "ok":
        if _is_auth_error(resp):
            result.update(status="FAIL", reason=FYERS_RELOGIN_REQUIRED,
                          quote_status=f"AUTH_ERROR:{resp.get('code')}",
                          operator_action_required=FYERS_RELOGIN_REQUIRED, ok=False)
        else:
            result.update(status="FAIL", reason=f"FYERS_QUOTE_ERROR:{resp.get('code')}",
                          quote_status="ERROR", ok=False,
                          operator_action_required="CHECK_FYERS_SERVICE")
        _log(LOG_FYERS, result)
        return result
    quoted = {(e.get("n") or "").strip(): (e.get("v") or {}).get("lp")
              for e in resp.get("d", [])}
    nifty_quotes_ok = all(quoted.get(s) for s in nifty_syms)
    result["quote_status"] = "OK" if nifty_quotes_ok else "NIFTY_QUOTE_MISSING"
    for name in ("BANKNIFTY", "SENSEX"):
        syms = [c[3] for c in checks if c[0] == name]
        if syms and not all(quoted.get(s) for s in syms):
            result["warnings"].append(f"{name}_QUOTE_MISSING")
    if not nifty_quotes_ok:
        result.update(status="FAIL", reason="NIFTY_QUOTE_MISSING", ok=False,
                      operator_action_required="CHECK_FYERS_SYMBOLS")
        _log(LOG_FYERS, result)
        return result

    # 5. history check on NIFTY CE over the last 5 calendar days (covers
    #    weekends/holidays — must return non-empty candles for a trading day)
    range_from = (today - timedelta(days=5)).isoformat()
    hresp = history(nifty_syms[0], range_from, today.isoformat())
    if isinstance(hresp, dict) and hresp.get("s") != "ok":
        code = hresp.get("code")
        try:
            icode = int(code)
        except (TypeError, ValueError):
            icode = None
        if icode == _FYERS_HISTORY_PERMISSION_CODE or \
                "additional permission" in str(hresp.get("message", "")).lower():
            result.update(status="FAIL", reason=FYERS_HISTORY_PERMISSION_MISSING,
                          history_status="PERMISSION_MISSING", ok=False,
                          operator_action_required=FYERS_HISTORY_PERMISSION_MISSING)
        elif _is_auth_error(hresp):
            result.update(status="FAIL", reason=FYERS_RELOGIN_REQUIRED,
                          history_status="AUTH_ERROR", ok=False,
                          operator_action_required=FYERS_RELOGIN_REQUIRED)
        else:
            result.update(status="FAIL", reason=f"FYERS_HISTORY_ERROR:{code}",
                          history_status="ERROR", ok=False,
                          operator_action_required="CHECK_FYERS_SERVICE")
        _log(LOG_FYERS, result)
        return result
    candles = (hresp or {}).get("candles") if isinstance(hresp, dict) else hresp
    count = len(candles or [])
    result["history_status"] = "OK" if count > 0 else "EMPTY"
    result["history_candle_count"] = count
    if count == 0:
        result.update(status="FAIL", reason="FYERS_HISTORY_EMPTY", ok=False,
                      operator_action_required="CHECK_FYERS_HISTORY")
        _log(LOG_FYERS, result)
        return result

    # 6. FYERS symbol-master note (refresh wrapper exists: SM3A monthly script;
    #    not auto-run here — it has its own safety window/cron)
    try:
        from app.models.symbol_master import find_master_file
        found, _ = find_master_file()
        if not found:
            result["warnings"].append("FYERS_SYMBOL_MASTER_MISSING — run "
                                      "scripts/monthly_refresh_symbol_master.py")
    except Exception:
        result["warnings"].append(FYERS_SYMBOL_REFRESH_NOT_FOUND)

    result.update(status="PASS", reason="OK", ok=True)
    _log(LOG_FYERS, result)
    return result


# ───────────────────────────────── main ────────────────────────────────────

def main() -> int:
    print(f"=== BROKER READINESS — {_now_ist().isoformat()} ===")
    z = check_zerodha_instruments()
    f = check_fyers_symbol_data()

    print(f"ZERODHA instruments: {z['status']} ({z['reason']})"
          + (f" | rows={z.get('row_count')}" if z.get("row_count") else ""))
    print(f"FYERS symbol/data:   {f['status']} ({f['reason']})"
          + (f" | candles={f.get('history_candle_count')}" if f.get("history_candle_count") else ""))
    for w in f.get("warnings", []):
        print(f"  warning: {w}")
    for r in (z, f):
        if r.get("operator_action_required"):
            print(f"  OPERATOR ACTION: {r['operator_action_required']}")

    code = 0
    if not z.get("ok"):
        code |= 1
    if not f.get("ok"):
        code |= 2
    _log(LOG_COMBINED, {"broker": "ALL", "event": "DAILY_SUMMARY",
                        "status": "PASS" if code == 0 else "FAIL",
                        "reason": f"exit={code}",
                        "zerodha_ok": z.get("ok"), "fyers_ok": f.get("ok")})
    print(f"=== exit {code} ===")
    return code


if __name__ == "__main__":
    sys.exit(main())
