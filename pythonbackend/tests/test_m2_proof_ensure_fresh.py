"""LIVE-15 — single-source-of-truth M2 proof ownership.

Proves m2_proof.ensure_fresh() is the sole owner of proof freshness/TTL/refresh/
locking/validation, and that the submit path never performs network egress. Covers
Scenarios A–E from the LIVE-15 spec.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.services import m2_proof
from app.services import live_readiness


def _proof(*, age_s: float = 0.0, static_ok: bool = True, all_ok: bool = True) -> dict:
    ts = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat()
    return {
        "tokenValid": all_ok,
        "brokerSessionReady": all_ok,
        "staticIpv4Ok": bool(static_ok and all_ok),
        "brokerValidationRecent": all_ok,
        "observedIp": "72.60.202.180",
        "expectedIp": "72.60.202.180",
        "proofTimestamp": ts,
    }


@pytest.fixture
def managed(monkeypatch):
    """Stateful proof holder + a counting fake build_and_write_proof (writes a FRESH
    proof into the holder). load_proof is monkeypatched to read the holder so no real
    file/network is touched."""
    holder = {"proof": None, "builds": 0, "fail": False, "sleep": 0.0}

    def _load_proof():
        return holder["proof"]

    def _build_and_write_proof(**_kw):
        if holder["sleep"]:
            time.sleep(holder["sleep"])
        holder["builds"] += 1
        if holder["fail"]:
            raise RuntimeError("EGRESS_PROOF_ERROR")
        holder["proof"] = _proof(age_s=0.0)  # fresh, all-ok
        return m2_proof.proof_status()

    monkeypatch.setattr(m2_proof, "load_proof", _load_proof)
    # ensure_fresh imports build_and_write_proof lazily from m2_preflight — patch there.
    import app.services.m2_preflight as pre
    monkeypatch.setattr(pre, "build_and_write_proof", _build_and_write_proof)
    return holder


# ── Scenario A — fresh proof → no refresh, READY ────────────────────────────────
@pytest.mark.asyncio
async def test_scenario_a_fresh_no_refresh(managed):
    managed["proof"] = _proof(age_s=5.0)  # well within refresh interval
    out = await m2_proof.ensure_fresh()
    assert managed["builds"] == 0          # NO refresh
    assert out is not None and out["staticIpv4Ok"] is True
    facts = live_readiness.collect_runtime_readiness_facts()
    assert facts["static_ipv4_ok"] is True  # execution + UI derive READY from same proof


# ── Scenario B — expired proof → exactly one refresh, READY ─────────────────────
@pytest.mark.asyncio
async def test_scenario_b_expired_one_refresh(managed):
    managed["proof"] = _proof(age_s=15 * 60)  # older than the 10-min refresh interval
    out = await m2_proof.ensure_fresh()
    assert managed["builds"] == 1          # refreshed once
    assert out is not None and out["staticIpv4Ok"] is True
    facts = live_readiness.collect_runtime_readiness_facts()
    assert facts["static_ipv4_ok"] is True


# ── Scenario C — refresh fails → fail closed, NOT READY, no fabricated success ──
@pytest.mark.asyncio
async def test_scenario_c_refresh_fails_closed(managed):
    managed["proof"] = None
    managed["fail"] = True
    out = await m2_proof.ensure_fresh()
    assert managed["builds"] == 1          # attempted
    assert out is None                     # fail closed — no proof returned
    facts = live_readiness.collect_runtime_readiness_facts()
    assert facts["static_ipv4_ok"] is None  # NOT READY


@pytest.mark.asyncio
async def test_scenario_c_failing_subproof_not_usable(managed):
    # Refresh "succeeds" to write, but the static-IP sub-proof failed → not usable.
    import app.services.m2_preflight as pre

    def _write_failing(**_kw):
        managed["builds"] += 1
        managed["proof"] = _proof(age_s=0.0, static_ok=False)
        return None

    pre.build_and_write_proof = _write_failing  # type: ignore
    managed["proof"] = None
    out = await m2_proof.ensure_fresh()
    assert out is None                     # staticIpv4Ok False → load_fresh_proof rejects


# ── Scenario D — concurrent callers → exactly one refresh, others wait ──────────
@pytest.mark.asyncio
async def test_scenario_d_concurrent_single_refresh(managed):
    managed["proof"] = _proof(age_s=20 * 60)  # stale
    managed["sleep"] = 0.05                    # make the refresh window overlap
    results = await asyncio.gather(*[m2_proof.ensure_fresh() for _ in range(10)])
    assert managed["builds"] == 1          # EXACTLY one refresh despite 10 callers
    assert all(r is not None and r["staticIpv4Ok"] is True for r in results)


# ── Scenario E — submit path: managed proof read, NO network egress ─────────────
@pytest.mark.asyncio
async def test_scenario_e_submit_no_network(managed, monkeypatch):
    # Any network egress attempt during fact collection must blow up the test.
    import app.services.m2_preflight as pre

    def _boom(*_a, **_k):
        raise AssertionError("submit path performed a network egress check")

    monkeypatch.setattr(pre, "egress_ip_proof", _boom)
    monkeypatch.setattr(pre, "build_and_write_proof", _boom)
    managed["proof"] = _proof(age_s=30.0)   # fresh managed proof already present

    facts = live_readiness.collect_runtime_readiness_facts()  # what the submit path calls
    assert facts["static_ipv4_ok"] is True  # read from cache, deterministic
    assert managed["builds"] == 0           # no refresh/network on the submit path
