"""M2 read-only proof artifact — file-backed, short TTL, NO secrets.

`scripts/m2_preflight.py --write-proof` writes this after the read-only egress-IP
+ broker (orderbook/tradebook) proofs pass. `evaluate_live_readiness()` consumes
a FRESH proof to clear the token/session/static-IP/broker-validation blockers.

HARD GUARANTEES:
  - Stores ONLY booleans, the observed/expected egress IP, status strings, a
    timestamp, and a source label. NEVER a token, api_key, or access_token.
  - Stale (> TTL) or failed proof does NOT clear blockers (readiness stays NO-GO).
  - The artifact cannot enable LIVE — it only records that read-only proofs passed.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROOF_TTL_SECONDS = 30 * 60  # 30 minutes — must be fresh for readiness to use it.
# LIVE-15 — proactive refresh cadence (kept well under the TTL) so the managed proof
# never drifts near expiry. ensure_fresh() refreshes when older than this.
PROOF_REFRESH_INTERVAL_SECONDS = 10 * 60  # 10 minutes
_SECRET_KEYS = {"token", "api_key", "apikey", "access_token", "accesstoken",
                "password", "secret", "authorization"}


def _proof_path() -> Path:
    from app.config import DATA_DIR  # type: ignore
    base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[2] / "data"
    return base / "m2_proof.json"


def _strip_secrets(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if k.strip().lower() not in _SECRET_KEYS}


def write_proof(proof: dict[str, Any]) -> dict[str, Any]:
    """Persist a proof artifact (secrets stripped, timestamp stamped)."""
    safe = _strip_secrets(dict(proof))
    safe["proofTimestamp"] = datetime.now(timezone.utc).isoformat()
    safe["readOnly"] = True
    p = _proof_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(safe, indent=2), encoding="utf-8")
    return safe


def load_proof() -> dict[str, Any] | None:
    try:
        return json.loads(_proof_path().read_text(encoding="utf-8"))
    except Exception:
        return None


def proof_age_seconds(proof: dict[str, Any]) -> float | None:
    ts = proof.get("proofTimestamp")
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:
        return None


def is_fresh(proof: dict[str, Any], ttl: int = PROOF_TTL_SECONDS) -> bool:
    age = proof_age_seconds(proof)
    return age is not None and 0 <= age <= ttl


def load_fresh_proof(ttl: int = PROOF_TTL_SECONDS) -> dict[str, Any] | None:
    """Return the proof ONLY if present, fresh, and all sub-proofs passed."""
    p = load_proof()
    if not p or not is_fresh(p, ttl):
        return None
    if not (p.get("tokenValid") and p.get("brokerSessionReady")
            and p.get("staticIpv4Ok") and p.get("brokerValidationRecent")):
        return None
    return p


def proof_status() -> dict[str, Any]:
    """Human/CLI status: missing / stale / failed / fresh. No secrets."""
    p = load_proof()
    if not p:
        return {"state": "MISSING", "fresh": False}
    age = proof_age_seconds(p)
    fresh = is_fresh(p)
    all_ok = bool(p.get("tokenValid") and p.get("brokerSessionReady")
                  and p.get("staticIpv4Ok") and p.get("brokerValidationRecent"))
    state = "FRESH" if (fresh and all_ok) else ("STALE" if not fresh else "FAILED")
    return {"state": state, "fresh": fresh, "ageSeconds": age, "allProofsPassed": all_ok,
            "proofTimestamp": p.get("proofTimestamp"), "source": p.get("source"),
            "observedIp": p.get("observedIp"), "expectedIp": p.get("expectedIp")}


def clear_proof() -> None:
    """Test helper — remove the artifact."""
    try:
        _proof_path().unlink()
    except FileNotFoundError:
        pass


# ── LIVE-15 — SINGLE OWNER of proof freshness ───────────────────────────────────
# Freshness, TTL, the refresh decision, concurrency locking, persistence, validation,
# and fail-closed handling live ONLY here. No consumer (readiness route, orchestrator,
# live_preparation, execution_service) may re-implement any of the above.
_refresh_lock = asyncio.Lock()


def _all_proofs_ok(proof: dict[str, Any] | None) -> bool:
    """A usable proof requires every read-only sub-proof to have passed."""
    return bool(proof and proof.get("tokenValid") and proof.get("brokerSessionReady")
                and proof.get("staticIpv4Ok") and proof.get("brokerValidationRecent"))


def _needs_refresh(proof: dict[str, Any] | None,
                   interval: int = PROOF_REFRESH_INTERVAL_SECONDS) -> bool:
    """Refresh required when the proof is missing, has a failed sub-proof, or is older
    than the proactive refresh interval."""
    if not _all_proofs_ok(proof):
        return True
    age = proof_age_seconds(proof)  # type: ignore[arg-type]
    return age is None or age > interval


async def ensure_fresh(
    *, refresh_interval: int = PROOF_REFRESH_INTERVAL_SECONDS
) -> dict[str, Any] | None:
    """THE single public entry for M2 proof freshness.

    Loads the proof, checks TTL, decides whether a refresh is required, refreshes
    (reusing the existing ``m2_preflight.build_and_write_proof`` — no duplicate proof
    generation, same on-disk artifact), persists, validates, and returns the validated
    proof — or ``None`` (fail closed). The caller never sees how the refresh happens.

    Concurrency: an ``asyncio.Lock`` + double-checked freshness guarantees exactly ONE
    refresh runs even under many concurrent callers; the rest reuse the just-written
    proof (no duplicate writes). The refresh performs network I/O and MUST NOT be called
    on the order-submit path — submit reads the managed proof via ``load_fresh_proof``.

    Fail-closed: a failed refresh (exception, or a proof whose sub-proofs did not pass)
    never fabricates success — it returns the validated proof if one is still fresh,
    else ``None``.
    """
    proof = load_proof()
    if not _needs_refresh(proof, refresh_interval):
        return load_fresh_proof()
    async with _refresh_lock:
        # Double-checked: another caller may have refreshed while we awaited the lock.
        proof = load_proof()
        if not _needs_refresh(proof, refresh_interval):
            return load_fresh_proof()
        try:
            from app.services.m2_preflight import build_and_write_proof
            await asyncio.to_thread(build_and_write_proof)
        except Exception:
            # Fail closed — never fabricate a passing proof.
            return load_fresh_proof()
        return load_fresh_proof()
