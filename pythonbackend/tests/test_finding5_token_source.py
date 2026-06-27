"""LIVE-13 Finding 5 — Zerodha token-source convergence.

The preflight/readiness validator (`zerodha_auth._extract_creds`) must use ONLY the
Broker Registry account's own token — with NO fallback to the legacy
`zerodha_model._access_token` (`zerodha-token.json`). This keeps the preflight path
and the order-submit path (`ZerodhaSendCapableAdapter` → `get_readonly_zerodha_creds`
→ registry) on a single source of truth, eliminating the divergence where preflight
could validate VALID on a token the order path would not use.
"""
from __future__ import annotations

from app.adapters import zerodha_auth as za
import app.models.zerodha_model as zm


def test_extract_creds_no_legacy_file_fallback(monkeypatch):
    # Legacy file token present, but the registry account has NO stored token.
    monkeypatch.setattr(zm, "_access_token", "LEGACY_FILE_TOKEN", raising=False)
    api_key, access_token = za._extract_creds(
        {"apiKey": "A", "accessToken": None, "tokenRef": None})
    assert api_key == "A"
    # Must NOT fall back to the legacy file token → preflight is honest (fails closed
    # exactly where the order path would have no registry token to use).
    assert access_token is None


def test_extract_creds_prefers_registry_account_token(monkeypatch):
    monkeypatch.setattr(zm, "_access_token", "LEGACY_FILE_TOKEN", raising=False)
    api_key, access_token = za._extract_creds({"apiKey": "A", "accessToken": "REG_TOKEN"})
    assert (api_key, access_token) == ("A", "REG_TOKEN")


def test_extract_creds_token_ref_accepted(monkeypatch):
    monkeypatch.setattr(zm, "_access_token", "LEGACY_FILE_TOKEN", raising=False)
    _, access_token = za._extract_creds({"apiKey": "A", "tokenRef": "REF_TOKEN"})
    assert access_token == "REF_TOKEN"
