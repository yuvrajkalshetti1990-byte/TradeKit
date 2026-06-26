"""LIVE-10A P3 — Zerodha broker-session operational CLI (read-only / validation).

ONE tool over the EXISTING broker_registry authority — no new validation logic:
  --status    read persisted session truth (no network)
  --validate  run the REAL read-only broker profile validation (refreshes tokenStatus
              + lastValidatedAt) then print status
  --refresh   alias of --validate (re-prove the session against the broker)

Exposes: connected, tokenStatus, tokenExpiry (IST daily model), lastValidatedAt.
Fail-closed: no strategyExecution account → non-zero exit. NO order/trade/position
call; cannot enable LIVE. No secrets printed.

Usage:
  python3 scripts/zerodha_session.py --status
  python3 scripts/zerodha_session.py --validate
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)


def _print(status: dict) -> None:
    print(json.dumps(status, indent=2, default=str))
    print(f"\n  present        : {status.get('present')}")
    print(f"  connected      : {status.get('connected')}")
    print(f"  tokenStatus    : {status.get('tokenStatus')}")
    print(f"  lastValidatedAt: {status.get('lastValidatedAt')}")
    print(f"  validationFresh: {status.get('validationFresh')} "
          f"(staleHours={status.get('validationStaleHours')})")


def main() -> int:
    ap = argparse.ArgumentParser(description="Zerodha broker session status/validate")
    ap.add_argument("--status", action="store_true", help="read persisted status (no network)")
    ap.add_argument("--validate", action="store_true", help="real broker validation + status")
    ap.add_argument("--refresh", action="store_true", help="alias of --validate")
    args = ap.parse_args()

    from app.services import broker_registry as reg
    if args.validate or args.refresh:
        acct = reg.get_strategy_execution_zerodha_account()
        if not acct:
            print("\nERROR: no single enabled strategyExecution ZERODHA account.",
                  file=sys.stderr)
            return 1
        print(f"  validating account: {acct.get('accountId')} (real read-only broker profile call)")
        try:
            reg.validate_account(acct["accountId"])
        except Exception as exc:
            print(f"\nERROR: validation failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1

    status = reg.get_strategy_execution_session_status()
    _print(status)
    # Fail-closed exit code: 0 only when connected (VALID + fresh).
    return 0 if status.get("connected") else 1


if __name__ == "__main__":
    sys.exit(main())
