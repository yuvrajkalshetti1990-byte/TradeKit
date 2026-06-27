"""LIVE-11B — operator-controlled LIVE capability (single persisted authority).

Validates the capability store + API + the submit-boundary gate:
  - disabled by default / after restart
  - enable survives restart; disable survives restart
  - invalid payload rejected (fail-closed — nothing written)
  - audit metadata persists
  - malformed store → fail-closed disabled
  - capability alone does NOT permit a broker mutation (kill switch / backstop hold)
"""
from __future__ import annotations

import importlib

import pytest

import app.services.live_capability as cap


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Isolate the capability store to a temp file (no dev-machine store leakage)."""
    p = tmp_path / "live_capability.json"
    monkeypatch.setattr(cap, "_store_path", lambda: p)
    return p


# ── default / restart ────────────────────────────────────────────────────────
def test_default_disabled_no_file(store):
    d = cap.load_capability()
    assert d["enabled"] is False and d["enabledBy"] is None and d["reason"] is None
    assert cap.is_capability_enabled() is False


def test_enable_survives_restart(store):
    cap.set_capability(enabled=True, reason="go-live drill", updated_by="yuvi")
    # "restart" = fresh read from disk (no in-memory state).
    assert cap.is_capability_enabled() is True
    d = cap.load_capability()
    assert d["enabled"] is True and d["enabledBy"] == "yuvi"
    assert d["reason"] == "go-live drill" and d["enabledAt"] is not None


def test_disable_survives_restart(store):
    cap.set_capability(enabled=True, reason="on", updated_by="op1")
    cap.set_capability(enabled=False, reason="stand down", updated_by="op2")
    assert cap.is_capability_enabled() is False
    d = cap.load_capability()
    assert d["enabled"] is False and d["disabledBy"] == "op2"
    assert d["disabledAt"] is not None
    # audit history of the prior enable is preserved.
    assert d["enabledBy"] == "op1" and d["enabledAt"] is not None


# ── validation / fail-closed ─────────────────────────────────────────────────
@pytest.mark.parametrize("kwargs", [
    {"enabled": "true", "reason": "x", "updated_by": "op"},   # non-bool enabled
    {"enabled": 1, "reason": "x", "updated_by": "op"},        # int not bool
    {"enabled": True, "reason": "", "updated_by": "op"},      # empty reason
    {"enabled": True, "reason": None, "updated_by": "op"},    # missing reason
    {"enabled": True, "reason": "x", "updated_by": ""},       # empty operator
    {"enabled": True, "reason": "x", "updated_by": None},     # missing operator
])
def test_invalid_payload_rejected_nothing_written(store, kwargs):
    with pytest.raises(ValueError):
        cap.set_capability(**kwargs)
    assert not store.exists()           # fail-closed: nothing persisted
    assert cap.is_capability_enabled() is False


def test_malformed_store_fails_closed(store):
    store.write_text("{ not json", encoding="utf-8")
    assert cap.is_capability_enabled() is False
    assert cap.load_capability()["enabled"] is False


def test_truthy_string_is_not_enabled(store):
    # A hand-edited store with enabled:"true" (string) must NOT read as enabled.
    store.write_text('{"enabled": "true"}', encoding="utf-8")
    assert cap.is_capability_enabled() is False


# ── gate: capability alone does not permit a broker mutation ──────────────────
@pytest.mark.asyncio
async def test_capability_enabled_alone_does_not_send(store, monkeypatch):
    """Even with operator capability ENABLED, the kill switch + live_send_allowed
    backstop still block — capability alone never reaches the adapter."""
    cap.set_capability(enabled=True, reason="drill", updated_by="yuvi")
    import app.services.live_execution_service as les
    # Real kill switch (engaged by default) + real live_send_allowed (False today).
    import app.adapters.live_kill_switch as ks
    ks.reset_for_tests()

    class _Rec:
        def __init__(self): self.calls = []
        async def place_order(self, o): self.calls.append(o); return {"brokerOrderId": "X"}

    a = _Rec()
    r = await les.submit_live_order(
        order={"broker_symbol": "NIFTY2660923300CE", "side": "BUY", "qty": 65,
               "product": "MIS", "order_type": "LIMIT", "limit_price": 70.0},
        correlation_id="c1", send_adapter=a)
    assert r["sent"] is False and a.calls == []
    assert r["reason"].startswith("KILL_SWITCH")  # blocked before capability backstop
