import os
import json
import logging
import re
import asyncio
import time
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from fyers_apiv3 import fyersModel

MARKET_TZ = ZoneInfo("Asia/Kolkata")
from app.config import FYERS_CLIENT_ID, FYERS_SECRET_KEY, FYERS_REDIRECT_URI, DATA_DIR
from app.services import raw_capture as _raw_capture

logger = logging.getLogger(__name__)

_token_path_env = os.getenv("FYERS_TOKEN_PATH")
TOKEN_FILE = Path(_token_path_env) if _token_path_env else DATA_DIR / "fyers-token.json"

_fyers_instance = None
_access_token = None
_auth_error_count = 0
_last_auth_attempt = 0

# Health instrumentation (read-only, no behavior change)
_last_validated_at: "datetime | None" = None
_last_validation_error: "str | None" = None
_history_last_fetch_at: "datetime | None" = None
_history_last_success_at: "datetime | None" = None
_history_last_error: "str | None" = None
_history_429_count_today: int = 0
_history_429_exhausted_count_today: int = 0
_ws_last_disconnect_at: "datetime | None" = None

def load_token():
    global _access_token, _refresh_token
    if TOKEN_FILE.exists():
        with open(TOKEN_FILE, "r") as f:
            try:
                data = json.load(f)
                _access_token = data.get("access_token")
                _refresh_token = data.get("refresh_token") or _refresh_token
                logger.info("Fyers token loaded from disk.")
            except Exception as e:
                logger.error(f"Failed to load Fyers token: {e}")


# ── Refresh-token flow (2026-07-13 P0 follow-up) ────────────────────────────
# Fyers access tokens die at 06:00 IST daily; the refresh token lives 15 days.
# With a stored refresh_token + FYERS_PIN, validate-refresh-token mints a new
# access token without the manual OAuth login — the failure mode that killed
# the 07-10 and 07-13 market opens.
_refresh_token: "str | None" = None
_refresh_last_attempt_mono: float = 0.0
_refresh_last_error: "str | None" = None
_refresh_last_success_at: "datetime | None" = None
_REFRESH_COOLDOWN_SEC = 300  # never hammer the endpoint (bad PIN → lockout risk)
_REFRESH_URL = "https://api-t1.fyers.in/api/v3/validate-refresh-token"

# Load token on startup
load_token()


def refresh_capability() -> dict:
    """Read-only view for health surfaces. Never includes secret values."""
    from app.config import FYERS_PIN
    return {
        "refreshTokenPresent": bool(_refresh_token),
        "pinConfigured": bool(FYERS_PIN),
        "lastAutoRefreshAt": _refresh_last_success_at.isoformat() if _refresh_last_success_at else None,
        "lastAutoRefreshError": _refresh_last_error,
    }


def refresh_access_token() -> bool:
    """
    Mint a fresh access token via POST /validate-refresh-token (blocking —
    call through asyncio.to_thread from async code). appIdHash matches the
    SDK's own recipe: sha256("client_id:secret_key"). Returns True only when
    a new access token was saved. Rate-limited by _REFRESH_COOLDOWN_SEC.
    Never logs or raises secret material.
    """
    global _refresh_last_attempt_mono, _refresh_last_error, _refresh_last_success_at
    from app.config import FYERS_PIN

    if not _refresh_token:
        _refresh_last_error = "no refresh_token stored (re-login once to capture it)"
        return False
    if not FYERS_PIN:
        _refresh_last_error = "FYERS_PIN not configured in .env"
        return False
    now_mono = time.monotonic()
    if now_mono - _refresh_last_attempt_mono < _REFRESH_COOLDOWN_SEC:
        # Keep the previous error; a cooled-down retry is not a new failure.
        return False
    _refresh_last_attempt_mono = now_mono

    import hashlib
    import requests
    payload = {
        "grant_type": "refresh_token",
        "appIdHash": hashlib.sha256(
            f"{FYERS_CLIENT_ID}:{FYERS_SECRET_KEY}".encode()).hexdigest(),
        "refresh_token": _refresh_token,
        "pin": FYERS_PIN,
    }
    try:
        resp = requests.post(_REFRESH_URL, json=payload, timeout=15)
        body = resp.json()
    except Exception as e:
        _refresh_last_error = f"{type(e).__name__}: {str(e)[:120]}"
        logger.warning(f"TOKEN_AUTO_REFRESH_FAILED | {_refresh_last_error}")
        return False

    new_access = body.get("access_token") if isinstance(body, dict) else None
    if body.get("s") == "ok" and new_access:
        # Some responses rotate the refresh token too — keep whichever is newest.
        new_refresh = body.get("refresh_token") or _refresh_token
        save_token(new_access, refresh_token=new_refresh)
        _refresh_last_error = None
        _refresh_last_success_at = datetime.now(MARKET_TZ)
        exp = get_token_expiry()
        logger.info(
            f"TOKEN_AUTO_REFRESHED | new access token valid to "
            f"{exp.isoformat() if exp else 'unknown'}"
        )
        return True

    _refresh_last_error = (
        f"code={body.get('code')} message={str(body.get('message'))[:120]}"
        if isinstance(body, dict) else f"http={resp.status_code}"
    )
    logger.warning(f"TOKEN_AUTO_REFRESH_FAILED | {_refresh_last_error}")
    return False


async def ensure_fresh_token() -> bool:
    """
    Async guard: True when the access token is usable (not provably expired),
    refreshing it first when it is expired and refresh is available.
    None-expiry (no token / undecodable) returns False — unknown is not usable.
    """
    expired = is_token_expired()
    if expired is False:
        return True
    if expired is None:
        return False
    return await asyncio.to_thread(refresh_access_token)


def get_token_expiry() -> "datetime | None":
    """
    Decode the JWT `exp` claim from the in-memory access token. Pure local
    decode — no network, no signature check. Returns None when the token is
    missing or not a decodable JWT (unknown ≠ expired: callers must fail-safe).
    """
    import base64
    tok = _access_token
    if not tok:
        return None
    try:
        # Tolerate the "APPID:jwt" combined form some Fyers flows use.
        if ":" in tok and tok.count(".") < 2:
            tok = tok.split(":", 1)[1]
        parts = tok.split(".")
        if len(parts) < 2:
            return None
        pad = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(pad))
        exp = payload.get("exp")
        if not exp:
            return None
        return datetime.fromtimestamp(int(exp), tz=MARKET_TZ)
    except Exception:
        return None


def is_token_expired() -> "bool | None":
    """
    True = token present and past its JWT exp (Fyers tokens die 06:00 IST daily).
    False = present and not yet expired. None = no token or undecodable (unknown).
    """
    exp = get_token_expiry()
    if exp is None:
        return None
    return datetime.now(tz=MARKET_TZ) >= exp


async def validate_token():
    """Verify if the current token is valid by making a lightweight profile call."""
    global _last_validated_at, _last_validation_error
    fyers = get_fyers_instance()
    if not fyers:
        _last_validation_error = "No Fyers instance (token missing or locked out)"
        return False

    try:
        # get_profile is a lightweight way to check token validity
        response = await asyncio.to_thread(fyers.get_profile)
        if response and response.get("s") == "ok":
            _last_validated_at = datetime.now(MARKET_TZ)
            _last_validation_error = None
            return True
        err_msg = (response or {}).get("message", "rejected") if response else "null response"
        _last_validation_error = f"Fyers rejected: {err_msg}"
        logger.warning(f"Fyers token validation failed: {response}")
        return False
    except Exception as e:
        _last_validation_error = f"{type(e).__name__}: {str(e)[:120]}"
        logger.error(f"Token validation error: {e}")
        return False

def get_fyers_instance():
    global _fyers_instance, _access_token, _auth_error_count, _last_auth_attempt
    
    # Check for lockout (30 seconds) if we've had too many errors recently
    now = time.time()
    if _auth_error_count >= 5 and (now - _last_auth_attempt) < 30:
        logger.warning("Fyers Auth Lockout: Too many failures. Please wait 30s.")
        return None

    if _fyers_instance:
        return _fyers_instance
    
    if not _access_token:
        load_token()
        
    if _access_token:
        try:
            _fyers_instance = fyersModel.FyersModel(
                client_id=FYERS_CLIENT_ID,
                token=_access_token,
                is_async=False,
                log_path=str(DATA_DIR)
            )
            return _fyers_instance
        except Exception as e:
            _auth_error_count += 1
            _last_auth_attempt = now
            logger.error(f"Failed to initialize FyersModel: {e}")
            return None
    return None

def save_token(token, refresh_token=None):
    global _access_token, _fyers_instance, _auth_error_count, _refresh_token
    _access_token = token
    if refresh_token:
        _refresh_token = refresh_token
    _fyers_instance = None       # force re-init with new token
    _auth_error_count = 0        # reset lockout counter
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"access_token": token}
    if _refresh_token:
        # Always persist the stored refresh token so a manual-paste save
        # (set-token route passes no refresh_token) cannot destroy it.
        payload["refresh_token"] = _refresh_token
    with open(TOKEN_FILE, "w") as f:
        json.dump(payload, f)
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass
    logger.info("Fyers token saved.")

def get_login_url():
    session = fyersModel.SessionModel(
        client_id=FYERS_CLIENT_ID,
        secret_key=FYERS_SECRET_KEY,
        redirect_uri=FYERS_REDIRECT_URI,
        response_type="code",
        grant_type="authorization_code"
    )
    return session.generate_authcode()

def handle_callback(auth_code):
    session = fyersModel.SessionModel(
        client_id=FYERS_CLIENT_ID,
        secret_key=FYERS_SECRET_KEY,
        redirect_uri=FYERS_REDIRECT_URI,
        response_type="code",
        grant_type="authorization_code"
    )
    session.set_token(auth_code)
    response = session.generate_token()
    
    if response.get("s") == "ok":
        token = response.get("access_token")
        # Capture the refresh token (valid 15 days) so the 06:00-IST daily
        # access-token expiry can self-heal via refresh_access_token().
        save_token(token, refresh_token=response.get("refresh_token"))
        return {"status": "success", "message": "Fyers connected!"}
    else:
        logger.error(f"Fyers auth failed: {response}")
        return {"status": "error", "message": response.get("message", "Unknown error")}

def fetch_market_price(symbol: str):
    """Generic fetch for any market symbol (NIFTY, BANKNIFTY, VIX)"""
    fyers = get_fyers_instance()
    if not fyers:
        return None
    
    data = {"symbols": symbol}
    
    try:
        response = fyers.quotes(data)
        _raw_capture.record("spot", data, response)
        if response.get("s") == "ok":
            quotes = response.get("d", [])
            if quotes:
                quote_data = quotes[0]
                quote = quote_data.get("v", {})
                return {
                    "price": quote.get("lp"),
                    "change": quote.get("ch"),
                    "changePercent": quote.get("chp"),
                    "symbol": symbol
                }
        elif response.get("code") == 403 or "blocked" in str(response).lower():
            from db.audit import save_operational_event
            asyncio.create_task(save_operational_event(
                event_type="CLOUDFLARE_BLOCK",
                message=f"Cloudflare block detected during quotes fetch for {symbol}",
                details={"severity": "CRITICAL", "response": response}
            ))
            logger.error(f"CLOUDFLARE BLOCK DETECTED: {response}")
    except Exception as e:
        logger.error(f"Fyers fetch error for {symbol}: {e}")
        
    return None

def fetch_nifty_price():
    return fetch_market_price("NSE:NIFTY50-INDEX")

_oc_cache = {}
_oc_cache_expiry = 30 # seconds

def fetch_fyers_option_chain(spot_price, count=5):
    """Fetch option chain with caching.

    `count` is Fyers' `strikecount` — strikes per side of ATM. Verified against
    the live API: 5 -> 15 rows, 20 -> 41 unique strikes, 50 -> 101 unique
    strikes. Max Pain is a full-chain argmin by definition (design §4.5), so
    callers that compute it pass a wide count; the default stays 5 so existing
    callers are unaffected.

    OPEN INTEREST: the raw Fyers v3 `optionchain` response DOES carry `oi`,
    `oich` (change vs previous close) and `prev_oi` per leg — verified against
    the live API 2026-07-27. This wrapper previously discarded all three, which
    is why the AI engine believed OI was NSE-only and depended on scraping
    nseindia.com for PCR and Max Pain. They are now preserved.

    The raw response carries NO implied-volatility field, so `impliedVolatility`
    is emitted as None. That is not a gap: `chain_features.compute_atm_iv`
    deliberately derives IV by Black-Scholes inversion from the traded LTP
    rather than trusting a provider-reported value.
    """
    cache_key = f"{spot_price}_{count}"
    now = time.time()
    
    if cache_key in _oc_cache:
        cached_data, timestamp = _oc_cache[cache_key]
        if now - timestamp < _oc_cache_expiry:
            return cached_data
            
    fyers = get_fyers_instance()
    if not fyers:
        return None
    
    # Fyers expects "NSE:NIFTY50-INDEX" or "NSE:NIFTY24O0325850CE"
    data = {
        "symbol": "NSE:NIFTY50-INDEX",
        "strikecount": count
    }
    
    try:
        response = fyers.optionchain(data)
        if response.get("s") == "ok":
            oc_data = response.get("data", {}) # Fyers V3 uses 'data'
            options = oc_data.get("optionsChain", [])
            
            # Reformat to our standard structure (group CE/PE by strike)
            strikes_map = {}
            expiry_date = "N/A"
            underlying_lp = oc_data.get("underlying_lp")
            
            for opt in options:
                symbol = opt.get("symbol", "")
                strike = opt.get("strike_price")
                
                # Extract spot price from the index item if we don't have it
                if (strike is None or strike < 0) and "INDEX" in symbol:
                    if not underlying_lp:
                        underlying_lp = opt.get("ltp")
                    continue
                
                if strike is None or strike < 0:
                    continue
                
                if strike not in strikes_map:
                    strikes_map[strike] = {"strikePrice": strike, "CE": {}, "PE": {}}
                
                otype = opt.get("option_type")
                
                # Extract expiry date if not already found
                if expiry_date == "N/A" and symbol:
                    match_w = re.search(r"NIFTY(\d{2})([1-9|O|N|D])(\d{2})", symbol)
                    match_m = re.search(r"NIFTY(\d{2})([A-Z]{3})", symbol)
                    
                    months_map = {
                        "1":"JAN","2":"FEB","3":"MAR","4":"APR","5":"MAY","6":"JUN","7":"JUL","8":"AUG","9":"SEP","O":"OCT","N":"NOV","D":"DEC",
                        "JAN":"JAN","FEB":"FEB","MAR":"MAR","APR":"APR","MAY":"MAY","JUN":"JUN","JUL":"JUL","AUG":"AUG","SEP":"SEP","OCT":"OCT","NOV":"NOV","DEC":"DEC"
                    }
                    
                    if match_w:
                        y, m, d = match_w.groups()
                        expiry_date = f"{d}-{months_map.get(m, m)}-20{y}"
                    elif match_m:
                        y, m = match_m.groups()
                        expiry_date = f"30-{months_map.get(m, m)}-20{y}"

                # Fill standard fields. Key names mirror the NSE option-chain
                # schema so both sources normalize through one code path
                # (chain_features.normalize_*): openInterest / changeinOpenInterest.
                standard_opt = {
                    "lastPrice": opt.get("ltp"),
                    "openPrice": opt.get("open"),
                    "totalTradedVolume": opt.get("volume"),
                    "impliedVolatility": opt.get("iv"),
                    "openInterest": opt.get("oi"),
                    "changeinOpenInterest": opt.get("oich"),
                    "previousOpenInterest": opt.get("prev_oi"),
                    "symbol": symbol
                }
                
                if otype == "CE":
                    strikes_map[strike]["CE"] = standard_opt
                elif otype == "PE":
                    strikes_map[strike]["PE"] = standard_opt

            formatted_data = []
            strike_prices = sorted(strikes_map.keys())
            for s in strike_prices:
                row = strikes_map[s]
                row["expiryDate"] = expiry_date
                formatted_data.append(row)
                
            result = {
                "underlyingValue": underlying_lp or spot_price,
                "strikePrices": strike_prices,
                "expiryDates": [expiry_date] if expiry_date != "N/A" else [],
                "data": formatted_data
            }
            _oc_cache[cache_key] = (result, time.time())
            return result
        else:
            logger.error(f"Fyers optionchain failed: {response}")
    except Exception as e:
        logger.error(f"Fyers optionchain error: {e}")
        
    return None

def fetch_option_chain_with_greeks(symbol="NSE:NIFTY50-INDEX", strikecount=15):
    """Option chain WITH broker Greeks (`greeks=1` — delta/gamma/theta/vega/iv
    per leg, per the fyers_apiv3 SDK docs). Additive sibling of
    fetch_fyers_option_chain; that function and its callers are untouched.

    No cache: the one consumer (Opening Move Strike) calls this once per day
    pre-open. Parsed DEFENSIVELY — the greeks-field response shape is not
    documented beyond the SDK docstring, so every field is a plain .get() and
    the caller must fall back to computed Black-Scholes when a leg is missing.

    Returns {"underlying": float|None, "strikes": {strike: {"CE": {...}, "PE": {...}}}}
    with per-leg keys ltp, iv, delta, gamma, theta, vega, oi, oich, volume —
    or None on any failure.
    """
    fyers = get_fyers_instance()
    if not fyers:
        return None
    try:
        response = fyers.optionchain({
            "symbol": symbol,
            "strikecount": strikecount,
            "greeks": 1,
        })
        if not response or response.get("s") != "ok":
            logger.error(f"Fyers optionchain(greeks=1) failed: {response}")
            return None
        oc_data = response.get("data", {})
        underlying = oc_data.get("underlying_lp")
        strikes: dict = {}
        for opt in oc_data.get("optionsChain", []):
            strike = opt.get("strike_price")
            sym = opt.get("symbol", "")
            if (strike is None or strike < 0) and "INDEX" in sym:
                if not underlying:
                    underlying = opt.get("ltp")
                continue
            if strike is None or strike < 0:
                continue
            otype = opt.get("option_type")
            if otype not in ("CE", "PE"):
                continue
            strikes.setdefault(float(strike), {})[otype] = {
                "ltp": opt.get("ltp"),
                "iv": opt.get("iv"),
                "delta": opt.get("delta"),
                "gamma": opt.get("gamma"),
                "theta": opt.get("theta"),
                "vega": opt.get("vega"),
                "oi": opt.get("oi"),
                "oich": opt.get("oich"),
                "volume": opt.get("volume"),
                "symbol": sym,
            }
        return {"underlying": underlying, "strikes": strikes}
    except Exception as e:
        logger.error(f"Fyers optionchain(greeks=1) error: {e}")
        return None


_history_cache = {}
_history_cache_expiry = 30  # seconds — short enough for live candle fetches to see fresh data
_history_semaphore = asyncio.Semaphore(1)

async def fetch_symbol_history(symbol, resolution="1", range_from=None, range_to=None):
    """Fetch historical data for a symbol with caching, serial throttling, and 429 retry."""
    cache_key = f"{symbol}_{resolution}_{range_from}_{range_to}"
    now_ts = time.time()

    if cache_key in _history_cache:
        cached_data, timestamp = _history_cache[cache_key]
        if now_ts - timestamp < _history_cache_expiry:
            return cached_data

    fyers = get_fyers_instance()
    if not fyers:
        return []

    try:
        if not range_from:
            now = datetime.now(MARKET_TZ)
            range_from = now.strftime("%Y-%m-%d")
            range_to = now.strftime("%Y-%m-%d")

        data = {
            "symbol": symbol,
            "resolution": resolution,
            "date_format": "1",
            "range_from": range_from,
            "range_to": range_to,
            "cont_flag": "1"
        }

        async with _history_semaphore:
            global _history_last_fetch_at, _history_last_success_at, _history_last_error
            global _history_429_count_today, _history_429_exhausted_count_today
            _history_last_fetch_at = datetime.now(MARKET_TZ)
            for attempt in range(1, 4):
                _t0 = time.time()
                response = await asyncio.to_thread(fyers.history, data)
                _raw_capture.record("history", {**data, "attempt": attempt}, response, (time.time() - _t0) * 1000)

                if response and response.get("s") == "ok":
                    candles = response.get("candles", [])
                    formatted = []
                    for c in candles:
                        formatted.append({
                            "date": datetime.fromtimestamp(c[0], MARKET_TZ).isoformat(),
                            "open": float(c[1]),
                            "high": float(c[2]),
                            "low": float(c[3]),
                            "close": float(c[4]),
                            "volume": int(c[5])
                        })
                    _history_cache[cache_key] = (formatted, now_ts)
                    _history_last_success_at = datetime.now(MARKET_TZ)
                    await asyncio.sleep(0.3)
                    return formatted

                _code = response.get("code") if response else None
                if _code == 429:
                    _history_429_count_today += 1
                    if attempt < 3:
                        logger.warning(f"FYERS_429_RETRY | symbol={symbol} | attempt={attempt}")
                        await asyncio.sleep(1.0)
                    else:
                        _history_429_exhausted_count_today += 1
                        logger.error(f"FYERS_429_EXHAUSTED | symbol={symbol} | returning empty — strike will be skipped")
                        return []
                else:
                    _err = (response or {}).get("message", str(response))[:200] if response else "null response"
                    _history_last_error = f"symbol={symbol} code={_code} msg={_err}"
                    logger.error(f"Fyers history failed for {symbol}: {response}")
                    return []
    except Exception as e:
        logger.error(f"Fyers history error for {symbol}: {e}")

    return []

_quotes_cache = {}
_quotes_cache_expiry = 5 # seconds

# ---------------------------------------------------------------------------
# Fyers WebSocket
# ---------------------------------------------------------------------------

_ws_socket = None  # module-level reference; tracks our live FyersDataSocket

def create_ws_socket(access_token: str, on_message, on_error, litemode: bool = False):
    """
    Return a connected FyersDataSocket, creating a fresh one if necessary.
    Resets the SDK singleton before construction to prevent __init__ re-running
    on a live connection.
    """
    global _ws_socket
    from fyers_apiv3.FyersWebsocket.data_ws import FyersDataSocket as _FDS
    if _ws_socket is not None and _ws_socket.is_connected():
        return _ws_socket
    # Reset the SDK singleton so we get a clean instance
    _FDS._instance = None
    _ws_socket = _FDS(
        access_token=access_token,
        on_message=on_message,
        on_error=on_error,
        log_path=str(DATA_DIR),
        reconnect=True,
        reconnect_retry=5,
        litemode=litemode,
    )
    return _ws_socket


def close_ws_socket() -> None:
    """Close and discard the active WebSocket connection."""
    global _ws_socket, _ws_last_disconnect_at
    if _ws_socket is not None:
        from fyers_apiv3.FyersWebsocket.data_ws import FyersDataSocket as _FDS
        try:
            _ws_socket.close_connection()
        except Exception:
            pass
        _FDS._instance = None
        _ws_socket = None
        _ws_last_disconnect_at = datetime.now(MARKET_TZ)


def fetch_positions():
    """Fetch live positions from Fyers."""
    fyers = get_fyers_instance()
    if not fyers:
        return None
    
    try:
        response = fyers.positions()
        if response and response.get("s") == "ok":
            return response.get("netPositions", [])
        else:
            logger.error(f"Fyers positions failed: {response}")
    except Exception as e:
        logger.error(f"Fyers positions error: {e}")
        
    return None

def fetch_quotes(symbols, use_cache: bool = True):
    """Fetch live quotes. Pass use_cache=False from the tick loop to bypass the 5s cache."""
    cache_key = ",".join(sorted(symbols))
    now = time.time()

    if use_cache and cache_key in _quotes_cache:
        cached_data, timestamp = _quotes_cache[cache_key]
        if now - timestamp < _quotes_cache_expiry:
            return cached_data
            
    fyers = get_fyers_instance()
    if not fyers:
        return None
    
    data = {"symbols": ",".join(symbols)}
    _t0 = time.time()
    response = fyers.quotes(data)
    _raw_capture.record("quotes", data, response, (time.time() - _t0) * 1000)

    if response and response.get("s") == "ok":
        _quotes_cache[cache_key] = (response, time.time())
        
    return response
