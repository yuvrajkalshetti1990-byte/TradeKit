"""Zerodha runtime helpers — read-only quote fallback + login-URL builder.

LIVE-13 (Finding 5 follow-up): the legacy FILE-based access token has been REMOVED.
Gone: ``zerodha-token.json``, the module-global ``_access_token``/``_kite_instance``,
and ``load_token`` / ``save_token`` / ``handle_callback`` / ``get_kite_instance``.

The Broker Registry (``broker_registry.json``) is now the SINGLE source of truth for
Zerodha credentials. Read-only quotes are fetched with registry-sourced creds
(``get_readonly_zerodha_creds``); the OAuth token exchange runs entirely through the
registry (``/api/v1/broker/accounts/{id}/zerodha/exchange-token``). This module never
reads or writes ``zerodha-token.json`` and holds NO token state.
"""
import logging

from kiteconnect import KiteConnect

logger = logging.getLogger(__name__)


def build_readonly_kite_instance(api_key, access_token):
    """Build a read-only KiteConnect from EXPLICIT (registry-sourced) credentials.

    Construction makes no network call; only ``kite.quote()`` (called by the caller)
    does. Never mutates global state; never places/cancels/modifies orders. Returns
    None when either credential is missing.
    """
    if not api_key or not access_token:
        return None
    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)
    return kite


# REMOVED: get_login_url().
#
# It built the login URL from the .env-sourced ZERODHA_API_KEY while the exchange
# that completes the round trip reads the per-account apiKey/apiSecret from the
# Broker Registry — so a login could be started under one Kite app and exchanged
# under another. The registry is the single credential authority (module header),
# and the account-scoped builder already exists:
#     app/services/broker_registry.py :: zerodha_login_url(account_id)
# reachable at GET /api/v1/broker/accounts/{account_id}/zerodha/login-url, which is
# what the UI calls. This module therefore no longer imports app.config at all.


def fetch_market_price(symbol: str):
    """Read-only index/VIX quote using Broker Registry creds (single source of truth).

    Returns None when no registry Zerodha creds are available or the quote fails. Used
    only as a display fallback when Fyers is down — never for strategy execution.
    """
    from app.adapters.zerodha_readonly import get_readonly_zerodha_creds
    creds = get_readonly_zerodha_creds()
    if not creds:
        return None
    api_key, access_token = creds
    kite = build_readonly_kite_instance(api_key, access_token)
    if not kite:
        return None
    try:
        quote = kite.quote([symbol])
        data = quote.get(symbol, {})
        return {
            "price": data.get("last_price"),
            "change": data.get("ohlc", {}).get("close", 0) - data.get("last_price", 0),
            "changePercent": data.get("change"),
            "symbol": symbol,
        }
    except Exception:
        return None


def fetch_nifty_price():
    return fetch_market_price("NSE:NIFTY 50")
