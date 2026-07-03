"""Shared test fixtures.

Resets the per-broker rate limiters before each test so the production default
token buckets (Phase 11) never leak depletion across tests and every test starts
with a full bucket. Tests that exercise the limiter configure their own strict
bucket via configure_rate_limit AFTER this reset.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _reset_broker_rate_limiters():
    try:
        from app.adapters.broker_rate_limit import reset_all_limiters
        reset_all_limiters()
    except Exception:
        pass
    yield
    try:
        from app.adapters.broker_rate_limit import reset_all_limiters
        reset_all_limiters()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def mock_execution_orchestrator_store_path(tmp_path, monkeypatch):
    """LIVE-17 — Sand box the execution_orchestrator.json store to tmp_path to prevent
    dirty local operator state from leaking across tests, while allowing set_selected_mode
    and state changes to work correctly per-test."""
    try:
        from app.services import execution_orchestrator
        monkeypatch.setattr(execution_orchestrator, "_store_path", lambda: tmp_path / "execution_orchestrator.json")
    except Exception:
        pass


