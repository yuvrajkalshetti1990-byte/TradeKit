#!/usr/bin/env python3
"""M2 pre-validation CLI — READ-ONLY. No order, no broker mutation, no secrets.

Usage:
  python scripts/m2_preflight.py --readiness        # print readiness verdict
  python scripts/m2_preflight.py --egress-ip        # print egress IP vs expected
  python scripts/m2_preflight.py --readonly-broker  # orderbook/tradebook proof

Exit code is non-zero when the corresponding proof is NOT GO (fail-closed).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

# Bootstrap pythonbackend/ onto sys.path (script lives in scripts/).
_BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)


def main() -> int:
    p = argparse.ArgumentParser(description="M2 pre-validation (read-only).")
    p.add_argument("--readiness", action="store_true")
    p.add_argument("--egress-ip", action="store_true")
    p.add_argument("--readonly-broker", action="store_true")
    p.add_argument("--write-proof", action="store_true",
                   help="run read-only egress+broker proofs and persist a no-secret proof artifact")
    p.add_argument("--proof-status", action="store_true",
                   help="show whether the readiness proof is fresh / stale / missing")
    args = p.parse_args()

    from app.services import m2_preflight as m2

    if args.write_proof:
        r = m2.build_and_write_proof()
        print(json.dumps(r, indent=2, default=str))
        return 0 if r.get("state") == "FRESH" else 1
    if args.proof_status:
        from app.services.m2_proof import proof_status
        r = proof_status()
        print(json.dumps(r, indent=2, default=str))
        return 0 if r.get("state") == "FRESH" else 1

    if args.readiness:
        r = asyncio.run(m2.readiness_report())
        print(json.dumps(r, indent=2, default=str))
        return 0 if r.get("strategyRunnerLiveAllowed") else 1
    if args.egress_ip:
        r = m2.egress_ip_proof()
        print(json.dumps(r, indent=2))
        return 0 if r.get("match") else 1
    if args.readonly_broker:
        r = m2.readonly_broker_proof()
        print(json.dumps(r, indent=2))
        return 0 if r.get("ok") else 1
    p.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
