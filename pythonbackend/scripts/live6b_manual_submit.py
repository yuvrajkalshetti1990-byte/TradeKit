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


def _load_creds(use_env_creds: bool = False) -> tuple[str, str, str]:
    """Load Zerodha creds. Returns (api_key, access_token, token_source).

    Phase 1E (P1-1): DEFAULT source is the Broker Registry's designated
    strategyExecution ZERODHA account — the SAME account the LTP preflight
    quote fallback uses. Env vars are an EXPLICIT override (--use-env-creds)
    and even then the adapter asserts they match the registry account before
    any broker call (MANUAL_SUBMIT_TOKEN_SOURCE_MISMATCH otherwise).
    """
    if use_env_creds:
        api_key = os.getenv("ZERODHA_API_KEY", "").strip()
        access_token = os.getenv("ZERODHA_ACCESS_TOKEN", "").strip()
        if not api_key:
            _die("--use-env-creds: ZERODHA_API_KEY is not set in environment")
        if not access_token:
            _die("--use-env-creds: ZERODHA_ACCESS_TOKEN is not set in environment")
        print("\n  tokenSource : ENV_OVERRIDE (explicit --use-env-creds; "
              "must still match the registry strategyExecution account)")
        return api_key, access_token, "ENV_OVERRIDE"

    from app.services.broker_registry import get_strategy_execution_zerodha_account
    acct = get_strategy_execution_zerodha_account()
    if acct is None:
        _die(
            "No single enabled ZERODHA account with roles.strategyExecution=true "
            "in the broker registry. Fix the registry, or use --use-env-creds "
            "(env creds must still match the registry account)."
        )
    if not acct["apiKey"] or not acct["accessToken"]:
        _die(
            "Registry strategyExecution ZERODHA account has no apiKey/accessToken "
            "stored. Complete the registry token flow first."
        )
    print(f"\n  tokenSource : BROKER_REGISTRY (account clientId={acct['clientId']}, "
          f"tokenStatus={acct['tokenStatus']})")
    return acct["apiKey"], acct["accessToken"], "BROKER_REGISTRY"


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="LIVE-6B: Manual Zerodha real-submit test (CLI-only, triple-gated)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--confirm", default=None,
                   help="Exact confirmation phrase (required for submit/cancel; not for --preflight-only)")

    # Preflight-only mode (read-only, no --confirm required)
    p.add_argument("--preflight-only", action="store_true",
                   help="Read-only LTP preflight — shows GO/NO-GO without placing an order")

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

    # M1.1 safer-limit flags
    p.add_argument("--use-fresh-far-safe-limit", action="store_true",
                   help="Ignore --limit-price; submit at a fresh-preflight far-safe "
                        "limit = LTP*(1 - far-safe-percent/100), tick-aligned. PREFERRED.")
    p.add_argument("--far-safe-percent", type=float, default=30.0,
                   help="Percent below LTP for --use-fresh-far-safe-limit (default 30.0)")
    p.add_argument("--allow-manual-limit-override", action="store_true",
                   help="Permit a manual --limit-price (still rejected if higher than the "
                        "fresh far-safe limit / not FAR_SAFE_RESTING). Default: blocked.")

    # DB-only status (read-only; no broker call)
    p.add_argument("--status", metavar="LIVE_ORDER_ID",
                   help="Read-only DB status for a live_order_id (no broker call)")

    # Cancel path
    p.add_argument("--cancel-live-order-id",
                   help="live_order_id to cancel (source=MANUAL_TEST_ONLY only)")

    # Credential source (Phase 1E / P1-1)
    p.add_argument("--use-env-creds", action="store_true",
                   help="EXPLICIT override: take creds from ZERODHA_API_KEY/"
                        "ZERODHA_ACCESS_TOKEN env vars instead of the Broker "
                        "Registry strategyExecution account (must still match "
                        "the registry account or the submit fails closed)")
    return p


async def _run_preflight_only(args: argparse.Namespace) -> int:
    """Read-only LTP preflight — no order placed, no DB write, no confirmation required.

    All candidate fields must be supplied explicitly via CLI args.
    candidateSource=CONFIG_INFERRED is never allowed for real submit.
    """
    if args.expiry is None:
        _die("--expiry is required for --preflight-only (must be explicit, not inferred from config)")
    if args.strike is None:
        _die("--strike is required for --preflight-only (must be explicit, not inferred from config)")
    if args.option_type is None:
        _die("--option-type is required for --preflight-only (must be explicit, not inferred from config)")

    try:
        expiry = date.fromisoformat(args.expiry)
    except ValueError:
        _die(f"--expiry must be YYYY-MM-DD, got '{args.expiry}'")
        return 1

    # All required fields were explicitly supplied via CLI args.
    candidate_source = "EXPLICIT_CLI"
    candidate_warnings: list[str] = []

    print("\n--- LIVE-6B LTP PREFLIGHT (read-only, no order) ---")
    print(f"  candidateSource : {candidate_source}")
    print(f"  underlying      : {args.underlying}")
    print(f"  expiry          : {expiry}")
    print(f"  strike          : {args.strike}")
    print(f"  optionType      : {args.option_type}")
    print(f"  side            : {args.side or '(not set)'}")
    print(f"  lots            : {args.lots}")
    print(f"  orderType       : LIMIT (only allowed in LIVE-6B)")
    print(f"  product         : {args.product}")
    print(f"  validity        : {args.validity}")
    if candidate_warnings:
        for w in candidate_warnings:
            print(f"  candidateWarning: {w}")
    print()

    from app.adapters.zerodha_live_adapter import run_ltp_preflight
    result = await run_ltp_preflight(
        underlying=args.underlying,
        expiry=expiry,
        strike=args.strike,
        option_type=args.option_type,
    )

    print(json.dumps(result, indent=2, default=str))

    # ── Provider attempts summary (Phase 2 UX) ────────────────────────────
    attempts = result.get("providerAttempts") or []
    if attempts:
        print("\n--- PROVIDER ATTEMPTS (priority order) ---")
        print(f"  {'PROVIDER':<10} {'STATUS':<18} REASON")
        for a in attempts:
            print(f"  {str(a.get('provider', '?')):<10} "
                  f"{str(a.get('status', '?')):<18} "
                  f"{a.get('freshnessReason') or a.get('reason') or '-'}")
        print(f"  selectedProvider : {result.get('selectedProvider')}")

    proof = result.get("ltpProof", {})
    if result.get("go"):
        print(f"\n--- GO ---")
        print(f"  ltp                : {proof.get('ltp')}")
        print(f"  proposedFarSafeLimit: {proof.get('proposedFarSafeLimit')}")
        print(f"  tickSize           : {proof.get('tickSize')}")
        print(f"  fillRiskAssessment : {proof.get('fillRiskAssessment')}")
        print(f"  sessionState       : {proof.get('sessionState')}")
        print(f"  providerSymbol     : {proof.get('providerSymbol')}")
        if proof.get("exchangeLastTradeTime"):
            print(f"  exchangeLastTrade  : {proof.get('exchangeLastTradeTime')} "
                  f"(age {proof.get('exchangeAgeSeconds')}s)")
        if proof.get("farSafeLimitExplanation"):
            print(f"  why this limit     : {proof.get('farSafeLimitExplanation')}")
        return 0

    print(f"\n--- NO-GO: {result.get('reason')} ---")
    print(f"  status        : {proof.get('status')}")
    print(f"  sessionState  : {proof.get('sessionState')}")
    print(f"  freshnessReason: {proof.get('freshnessReason')}")
    if proof.get("operatorMessage"):
        print(f"  what this means: {proof.get('operatorMessage')}")
    if proof.get("warnings"):
        for w in proof["warnings"]:
            print(f"  warning: {w}")
    return 1


async def _run_submit(args: argparse.Namespace, api_key: str, access_token: str,
                      token_source: str = "UNSPECIFIED") -> int:
    # CLI-level hard rejections (before calling the adapter).
    # --use-fresh-far-safe-limit computes the price internally; --limit-price optional then.
    if args.limit_price is None and args.use_fresh_far_safe_limit:
        args.limit_price = 0.0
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
    print(f"  tokenSource : {token_source}")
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
        token_source=token_source,
        use_fresh_far_safe_limit=args.use_fresh_far_safe_limit,
        far_safe_percent=args.far_safe_percent,
        allow_manual_limit_override=args.allow_manual_limit_override,
    )

    print(json.dumps(result, indent=2, default=str))

    if result.get("accepted"):
        print("\n--- ORDER PLACED ---")
        print(f"  live_order_id   : {result.get('live_order_id')}")
        print(f"  broker_order_id : {result.get('brokerOrderId')}")
        print(f"  status          : {result.get('status')}")
        print(f"  tag             : {result.get('tag')}")
        print(f"  tokenSource     : {result.get('tokenSource')}")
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


_OPEN_STATES = (
    "CREATED", "SUBMITTING", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED",
    "CANCEL_REQUESTED", "MODIFY_REQUESTED", "UNKNOWN", "RECONCILIATION_REQUIRED",
)


async def _run_status(live_order_id: str) -> int:
    """DB-only read-only status for a live_order_id. No broker call, no mutation."""
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute("SELECT * FROM live_orders WHERE id=?", (live_order_id,)) as c:
            row = await c.fetchone()
        if row is None:
            print(f"live_order_id {live_order_id} NOT FOUND")
            return 1
        o = dict(row)
        async with db.execute(
            "SELECT side,fill_qty,fill_price,fill_time,source FROM broker_fills WHERE live_order_id=?",
            (live_order_id,)) as c:
            fills = [dict(r) for r in await c.fetchall()]
        ph = ", ".join("?" for _ in _OPEN_STATES)
        async with db.execute(
            f"SELECT COUNT(*) FROM live_orders WHERE status IN ({ph})", _OPEN_STATES) as c:
            open_count = (await c.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM live_orders WHERE reconciliation_status='RECONCILIATION_REQUIRED'") as c:
            recon_count = (await c.fetchone())[0]
    print("--- LIVE-6B STATUS (DB-only, read-only) ---")
    for k in ("id", "broker_order_id", "status", "broker_status", "filled_qty",
              "avg_fill_price", "filled_at", "reconciliation_status", "reconciliation_reason"):
        print(f"  {k:22}: {o.get(k)}")
    print(f"  broker_fills           : {len(fills)} {fills if fills else ''}")
    print(f"  open_orders (all)      : {open_count}")
    print(f"  reconciliation_required: {recon_count}")
    return 0


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()

    # Preflight-only: read-only, no confirmation required, no creds required.
    if args.preflight_only:
        return asyncio.run(_run_preflight_only(args))

    # DB-only status: read-only, no confirmation/creds, no broker call.
    if args.status:
        return asyncio.run(_run_status(args.status))

    # Submit / cancel path: confirmation gate checked first.
    if args.confirm != REQUIRED_CONFIRMATION_TEXT:
        _die(
            f"Confirmation text does not match.\n"
            f"  Required: {REQUIRED_CONFIRMATION_TEXT}\n"
            f"  Got:      {args.confirm}"
        )

    api_key, access_token, token_source = _load_creds(use_env_creds=args.use_env_creds)

    if args.cancel_live_order_id:
        return asyncio.run(_run_cancel(args, api_key, access_token))
    return asyncio.run(_run_submit(args, api_key, access_token, token_source))


if __name__ == "__main__":
    sys.exit(main())
