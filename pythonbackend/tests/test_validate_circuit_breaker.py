"""Phase 1 — Zerodha validate safety: no event-loop block, no network inside the
registry lock, bounded timeout, circuit breaker with cached/inconclusive response.

Fully mocked HTTP (http_get injection) — no network, no real broker call.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.services.broker_registry as reg  # noqa: E402


def _setup(account_id="z1"):
    f = Path(tempfile.mkdtemp()) / "r.json"
    reg._REGISTRY_FILE = f
    f.write_text(json.dumps({
        "accounts": [{
            "id": account_id, "broker": "ZERODHA", "accountName": "Z", "enabled": True,
            "apiKey": "k", "accessToken": "t", "roles": {"strategyExecution": True},
        }],
        "routing": reg._default_routing(),
    }))
    reg._validate_cb.clear()  # isolate breaker state per test


def _net_fail(url, headers):
    raise OSError("connection refused")


def _ok(url, headers):
    return 200, {"status": "success", "data": {
        "user_id": "AB1", "broker": "ZERODHA", "exchanges": ["NFO"],
        "products": ["MIS"], "order_types": ["LIMIT"],
    }}


def test_network_call_not_inside_registry_lock():
    """The spy proves the lock is FREE while the network call runs: if validate held
    _lock during the call, this non-blocking acquire would fail."""
    _setup()
    seen = {"lock_free": None}

    def spy(url, headers):
        got = reg._lock.acquire(blocking=False)
        seen["lock_free"] = got
        if got:
            reg._lock.release()
        return _ok(url, headers)

    out = reg.validate_account("z1", http_get=spy)
    assert seen["lock_free"] is True
    assert out["validation"]["status"] == "VALID"


def test_circuit_opens_after_threshold_and_returns_cached():
    _setup()
    calls = {"n": 0}

    def counting_fail(url, headers):
        calls["n"] += 1
        raise OSError("boom")

    # CB_FAIL_THRESHOLD consecutive NETWORK failures open the breaker.
    for _ in range(reg.CB_FAIL_THRESHOLD):
        r = reg.validate_account("z1", http_get=counting_fail)
        assert r["validation"]["status"] == "UNKNOWN"
    n_after_fails = calls["n"]
    assert n_after_fails == reg.CB_FAIL_THRESHOLD

    # Next call: breaker OPEN → cached/inconclusive, NO new network call.
    r = reg.validate_account("z1", http_get=counting_fail)
    assert r["validation"]["reason"] == "CIRCUIT_OPEN_CACHED"
    assert r["validation"]["circuitOpen"] is True
    assert calls["n"] == n_after_fails  # http_get NOT called again


def test_conclusive_result_resets_breaker():
    _setup()
    # Two failures (below threshold), then a success resets the counter.
    reg.validate_account("z1", http_get=_net_fail)
    reg.validate_account("z1", http_get=_net_fail)
    out = reg.validate_account("z1", http_get=_ok)
    assert out["validation"]["status"] == "VALID"
    assert reg._validate_cb.get("z1", {}).get("fails", 0) == 0
    assert reg._cb_is_open("z1") is False


def test_default_http_get_uses_bounded_timeout():
    """The real getter must use explicit bounded httpx.Timeout, not an unbounded /
    single-blanket value (read in source to avoid a real network call)."""
    import inspect
    from app.adapters import zerodha_auth as za
    src = inspect.getsource(za._default_http_get)
    assert "httpx.Timeout(" in src
    assert "connect=" in src and "read=" in src
