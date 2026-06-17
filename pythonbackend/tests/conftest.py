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
