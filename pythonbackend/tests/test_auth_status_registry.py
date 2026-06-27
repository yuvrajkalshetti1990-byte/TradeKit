"""Phase 1 — /auth/status uses the broker REGISTRY as the single authority for
`zerodhaConnected`, not the legacy module-global token (which diverged).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.routes.auth_routes as ar  # noqa: E402
from app.services import broker_registry as reg  # noqa: E402
from app.models import fyers_model, zerodha_model  # noqa: E402


@pytest.mark.asyncio
async def test_registry_valid_overrides_empty_legacy_token(monkeypatch):
    # Registry says a Zerodha account is VALID; the legacy module global is EMPTY.
    monkeypatch.setattr(reg, "zerodha_connected", lambda: True)
    monkeypatch.setattr(zerodha_model, "_access_token", None, raising=False)
    monkeypatch.setattr(fyers_model, "_access_token", None, raising=False)

    out = await ar.status_payload()
    assert out["zerodhaConnected"] is True          # registry authority wins
    assert out["zerodhaLegacyTokenPresent"] is False  # diagnostic reflects the global
    assert out["connected"] is True
    assert out["broker"] == "Zerodha"


@pytest.mark.asyncio
async def test_registry_not_connected_when_no_valid_account(monkeypatch):
    monkeypatch.setattr(reg, "zerodha_connected", lambda: False)
    monkeypatch.setattr(zerodha_model, "_access_token", None, raising=False)
    monkeypatch.setattr(fyers_model, "_access_token", None, raising=False)

    out = await ar.status_payload()
    assert out["zerodhaConnected"] is False
    assert out["connected"] is False
    assert out["broker"] is None


@pytest.mark.asyncio
async def test_registry_read_failure_fails_closed(monkeypatch):
    """LIVE-13 (Finding 5) — the legacy file-token fallback was REMOVED. A registry
    read error now fails CLOSED (zerodhaConnected=False); a legacy token is never
    trusted (there is no longer a legacy file token to trust)."""
    def _boom():
        raise RuntimeError("registry unreadable")
    monkeypatch.setattr(reg, "zerodha_connected", _boom)
    monkeypatch.setattr(fyers_model, "_access_token", None, raising=False)

    out = await ar.status_payload()
    assert out["zerodhaConnected"] is False          # fail-closed, not legacy fallback
    assert out["connected"] is False
    assert out["broker"] is None
    assert out["zerodhaLegacyTokenPresent"] is False  # legacy diagnostic permanently False
