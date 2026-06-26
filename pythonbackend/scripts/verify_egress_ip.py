"""LIVE-8C P3 — egress-IP verification CLI (read-only).

Verifies the outgoing IP against the configured expected IP / allowlist
(env LIVE_EXPECTED_EGRESS_IP / LIVE_EXPECTED_EGRESS_ALLOWLIST, default prod IP).
Fail-closed: any error → match=False, non-zero exit. No secrets, no mutation.

Usage:
  python3 scripts/verify_egress_ip.py
"""
from __future__ import annotations

import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)


def main() -> int:
    from app.services.m2_preflight import egress_ip_proof, validate_egress_config
    # Configuration validation (LIVE-10A P4) — fail-closed on bad/empty config.
    cfg = validate_egress_config()
    print("\n--- Egress config validation ---")
    print(json.dumps(cfg, indent=2, default=str))
    if not cfg["valid"]:
        print(f"\n  CONFIG INVALID: {cfg['error']} (invalid={cfg['invalid']})")
        return 1
    proof = egress_ip_proof()  # real egress fetch (ipify) unless tests inject
    print("\n--- Egress IP verification (read-only) ---")
    print(json.dumps(proof, indent=2, default=str))
    print(f"\n  currentEgressIp : {proof.get('egressIp')}")
    print(f"  expectedIp      : {proof.get('expectedIp')}")
    print(f"  allowlist       : {proof.get('allowlist')}")
    print(f"  matchStatus     : {proof.get('match')}")
    if proof.get("error"):
        print(f"  error           : {proof.get('error')}")
    return 0 if proof.get("match") else 1


if __name__ == "__main__":
    sys.exit(main())
