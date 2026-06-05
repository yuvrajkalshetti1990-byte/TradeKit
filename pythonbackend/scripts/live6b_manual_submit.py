#!/usr/bin/env python3
"""
LIVE-6B: Manual controlled Zerodha real-submit test path (CLI-only).

Triple-gated. One LIMIT BUY only. One lot (65). NIFTY only.
No StrategyRunner. No UI. No automation. No MARKET order.

Real execution requires SEPARATE OPERATOR ACTION after reviewing this script and
its output. DO NOT run during automated tests — tests use mocked Zerodha responses.

Usage — submit:
    ../.venv/bin/python3 scripts/live6b_manual_submit.py \\
        --underlying NIFTY \\
        --expiry YYYY-MM-DD \\
        --strike 23300 \\
        --option-type CE \\
        --side BUY \\
        --lots 1 \\
        --limit-price 1.00 \\
        --product MIS \\
        --validity DAY \\
        --confirm "I_UNDERSTAND_THIS_WILL_PLACE_A_REAL_ZERODHA_ORDER"

Usage — cancel:
    ../.venv/bin/python3 scripts/live6b_manual_submit.py \\
        --cancel-live-order-id <live_order_id> \\
        --confirm "I_UNDERSTAND_THIS_WILL_PLACE_A_REAL_ZERODHA_ORDER"

Required environment:
    ZERODHA_MANUAL_SUBMIT_TEST_ENABLED=true
    ZERODHA_API_KEY=<api_key>
    ZERODHA_ACCESS_TOKEN=<access_token>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import date

# Bootstrap pythonbackend/ onto sys.path (script lives in scripts/).
_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

from app.adapters.zerodha_live_adapter import (  # noqa: E402
    REQUIRED_CONFIRMATION_TEXT,
    MANUAL_SUBMIT_SOURCE,
    submit_manual_test_limit_order,
    cancel_manual_test_order,
)


def _die(msg: str) -> None:
    print(f"\nERROR: {msg}\n", file=sys.stderr)
    sys.exit(1)


def _load_creds() -> tuple[str, str]:
    api_key = os.getenv("ZERODHA_API_KEY", "").strip()
    access_token = os.getenv("ZERODHA_ACCESS_TOKEN", "").strip()
    if not api_key:
        _die("ZERODHA_API_KEY is not set in environment")
    if not access_token:
        _die("ZERODHA_ACCESS_TOKEN is not set in environment")
    return api_key, access_token


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="LIVE-6B: Manual Zerodha real-submit test (CLI-only, triple-gated)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--confirm", required=True,
                   help="Exact confirmation phrase (required)")

    # Submit path
    sub = p.add_argument_group("Submit (omit all if using --cancel-live-order-id)")
    sub.add_argument("--underlying", default="NIFTY",
                     help="Underlying (NIFTY only in this phase)")
    sub.add_argument("--expiry", help="Option expiry YYYY-MM-DD")
    sub.add_argument("--strike", type=float, help="Strike price (e.g. 23300)")
    sub.add_argument("--option-type", choices=["CE", "PE"], help="CE or PE")
    sub.add_argument("--side", choices=["BUY"], default="BUY",
                     help="BUY only — SELL is rejected in this phase")
    sub.add_argument("--lots", type=int, default=1,
                     help="Number of lots (must be 1)")
    sub.add_argument("--limit-price", type=float,
                     help="LIMIT price (MARKET is rejected in this phase)")
    sub.add_argument("--product", default="MIS", choices=["MIS"],
                     help="MIS only")
    sub.add_argument("--validity", default="DAY", choices=["DAY"],
                     help="DAY only")

    # Cancel path
    p.add_argument("--cancel-live-order-id",
                   help="live_order_id to cancel (source=MANUAL_TEST_ONLY only)")
    return p


async def _run_submit(args: argparse.Namespace, api_key: str, access_token: str) -> int:
    # CLI-level hard rejections (before calling the adapter).
    if args.side != "BUY":
        _die("SELL is not allowed in LIVE-6B")
    if args.limit_price is None:
        _die("--limit-price is required (MARKET orders are not allowed in LIVE-6B)")
    if args.expiry is None:
        _die("--expiry is required")
    if args.strike is None:
        _die("--strike is required")
    if args.option_type is None:
        _die("--option-type is required")
    if args.lots != 1:
        _die(f"--lots must be 1, got {args.lots}")

    try:
        expiry = date.fromisoformat(args.expiry)
    except ValueError:
        _die(f"--expiry must be YYYY-MM-DD, got '{args.expiry}'")
        return 1  # unreachable; satisfies type checker

    print("\n--- LIVE-6B SUBMIT ---")
    print(f"  underlying  : {args.underlying}")
    print(f"  expiry      : {expiry}")
    print(f"  strike      : {args.strike}")
    print(f"  option_type : {args.option_type}")
    print(f"  side        : BUY (only allowed side)")
    print(f"  lots        : {args.lots}  (quantity = 65)")
    print(f"  limit_price : {args.limit_price}")
    print(f"  product     : {args.product}")
    print(f"  validity    : {args.validity}")
    print(f"  source      : {MANUAL_SUBMIT_SOURCE}")
    print()

    # Initialize DB before calling the adapter.
    from db.database import init_db
    await init_db()

    result = await submit_manual_test_limit_order(
        underlying=args.underlying,
        expiry=expiry,
        strike=args.strike,
        option_type=args.option_type,
        limit_price=args.limit_price,
        lots=args.lots,
        product=args.product,
        validity=args.validity,
        api_key=api_key,
        access_token=access_token,
        confirmation=args.confirm,
        source=MANUAL_SUBMIT_SOURCE,
    )

    print(json.dumps(result, indent=2, default=str))

    if result.get("accepted"):
        print("\n--- ORDER PLACED ---")
        print(f"  live_order_id   : {result.get('live_order_id')}")
        print(f"  broker_order_id : {result.get('brokerOrderId')}")
        print(f"  status          : {result.get('status')}")
        print(f"\nTo cancel:")
        print(f"  {result.get('cancelInstruction')}")
        return 0

    print(f"\n--- REJECTED: {result.get('reason')} ---")
    if result.get("detail"):
        print(f"  detail: {result.get('detail')}")
    if result.get("reconciliationRequired"):
        print("  RECONCILIATION REQUIRED — check Kite manually")
    return 1


async def _run_cancel(args: argparse.Namespace, api_key: str, access_token: str) -> int:
    print("\n--- LIVE-6B CANCEL ---")
    print(f"  live_order_id : {args.cancel_live_order_id}")
    print()

    from db.database import init_db
    await init_db()

    result = await cancel_manual_test_order(
        live_order_id=args.cancel_live_order_id,
        api_key=api_key,
        access_token=access_token,
        confirmation=args.confirm,
    )

    print(json.dumps(result, indent=2, default=str))

    if result.get("accepted"):
        print("\n--- CANCELLED ---")
        print(f"  broker_order_id : {result.get('brokerOrderId')}")
        print(f"  status          : {result.get('status')}")
        return 0

    print(f"\n--- CANCEL FAILED: {result.get('reason')} ---")
    if result.get("detail"):
        print(f"  detail: {result.get('detail')}")
    if result.get("reconciliationRequired"):
        print("  RECONCILIATION REQUIRED — check Kite manually")
    return 1


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()

    # Confirmation gate — checked before anything else.
    if args.confirm != REQUIRED_CONFIRMATION_TEXT:
        _die(
            f"Confirmation text does not match.\n"
            f"  Required: {REQUIRED_CONFIRMATION_TEXT}\n"
            f"  Got:      {args.confirm}"
        )

    api_key, access_token = _load_creds()

    if args.cancel_live_order_id:
        return asyncio.run(_run_cancel(args, api_key, access_token))
    return asyncio.run(_run_submit(args, api_key, access_token))


if __name__ == "__main__":
    sys.exit(main())
