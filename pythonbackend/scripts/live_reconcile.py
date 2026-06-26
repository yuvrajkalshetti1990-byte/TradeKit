"""Phase 3 — Manual LIVE reconciliation CLI (read-only by default).

Wires the LIVE-9 pure-report reconciliation engine to REAL (read-only)
Zerodha orderbook/tradebook state, plus broker-confirmed order-status sync
and restart recovery for in-flight orders.

DEFAULT BEHAVIOUR IS READ-ONLY: fetch broker state (GET only), compare
against DB truth, print the report. Nothing is written unless an explicit
mutation flag is passed:

  --persist            persist the report's blocking state (reconciliation_state)
  --mark-clean         explicitly clear the blocking state (operator decision)
  --sync-order ID      broker-confirmed status sync for one live_order
  --poll ID            bounded polling sync (stops at terminal state)
  --restart-recovery   list in-flight orders + proposed resolutions (report only)
  --restart-recovery --apply   actually run the sync for each in-flight order

NEVER: places, modifies, cancels an order; squares off; retries a submit.
Not importable from StrategyRunner/routes — CLI only, like live6b_manual_submit.

Usage:
  python scripts/live_reconcile.py                       # read-only report
  python scripts/live_reconcile.py --persist             # report + persist state
  python scripts/live_reconcile.py --sync-order <id>
  python scripts/live_reconcile.py --poll <id> --attempts 5
  python scripts/live_reconcile.py --restart-recovery
  python scripts/live_reconcile.py --restart-recovery --apply
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

# Bootstrap pythonbackend/ onto sys.path (script lives in scripts/).
_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)


def _die(msg: str) -> None:
    print(f"\nERROR: {msg}\n", file=sys.stderr)
    sys.exit(1)


def _creds() -> tuple[str, str]:
    from app.adapters.zerodha_readonly import get_readonly_zerodha_creds
    creds = get_readonly_zerodha_creds()
    if creds is None:
        _die("No single enabled ZERODHA strategyExecution account with stored "
             "creds in the broker registry. Complete the registry token flow.")
    print("  tokenSource : BROKER_REGISTRY (strategyExecution account)")
    return creds


async def _run_report(persist: bool, mark_clean: bool) -> int:
    from app.adapters.zerodha_readonly import (
        fetch_kite_orderbook, fetch_kite_tradebook,
        kite_order_to_simulated, kite_trade_to_simulated_fill,
    )
    from app.adapters.live_reconciliation import (
        reconcile_live_state, persist_reconciliation_state,
        mark_reconciliation_clean,
    )
    from db.database import init_db
    await init_db()

    api_key, access_token = _creds()

    print("\n--- FETCH (read-only GET) ---")
    ob = fetch_kite_orderbook(api_key=api_key, access_token=access_token)
    if not ob["ok"]:
        _die(f"Orderbook fetch failed: {ob['error']} — report aborted (no DB write).")
    tb = fetch_kite_tradebook(api_key=api_key, access_token=access_token)
    if not tb["ok"]:
        _die(f"Tradebook fetch failed: {tb['error']} — report aborted (no DB write).")

    orders = [kite_order_to_simulated(o) for o in (ob["data"] or [])]
    fills = [kite_trade_to_simulated_fill(t) for t in (tb["data"] or [])]
    print(f"  broker orders : {len(orders)}")
    print(f"  broker fills  : {len(fills)}")

    report = await reconcile_live_state(orders, fills, [])
    print("\n--- RECONCILIATION REPORT ---")
    print(json.dumps(report.to_dict(), indent=2, default=str))
    print(f"\n  overallStatus : {report.overallStatus}")
    for r in report.blockingReasons:
        print(f"  BLOCKING      : {r}")

    if persist:
        state = await persist_reconciliation_state(
            report, source="KITE_READONLY", mode="OPERATOR_CLI")
        print(f"\n  persisted reconciliation state: {state.get('status')}")
    if mark_clean:
        if report.overallStatus == "RECONCILIATION_REQUIRED":
            _die("Refusing --mark-clean: the current report is "
                 "RECONCILIATION_REQUIRED. Resolve mismatches first.")
        state = await mark_reconciliation_clean(
            source="KITE_READONLY", mode="OPERATOR_CLI")
        print(f"\n  reconciliation state cleared: {state.get('status')}")
    if not persist and not mark_clean:
        print("\n  (read-only run — nothing persisted; use --persist to record)")

    return 0 if report.overallStatus == "OK" else 1


async def _run_positions(persist: bool) -> int:
    """LIVE-7C — orderbook + tradebook + NET POSITION reconciliation via the runtime
    reconciler (read-only). With --persist, records the verdict the submit gate
    consumes. Fail-closed: missing creds / fetch failure persist
    MANUAL_INTERVENTION_REQUIRED."""
    from app.services.live_lifecycle_runtime import run_position_reconciliation
    from db.database import init_db
    await init_db()

    out = await run_position_reconciliation(persist=persist)
    print(json.dumps(out, indent=2, default=str))
    if not out.get("ok"):
        print(f"\n  RECON FAILED (fail-closed): {out.get('error')}")
        return 1
    print(f"\n  overallStatus : {out.get('overallStatus')}")
    for r in out.get("blockingReasons", []):
        print(f"  BLOCKING      : {r}")
    if persist and out.get("state"):
        print(f"  persisted     : {out['state'].get('status')}")
    elif not persist:
        print("\n  (read-only run — nothing persisted; use --persist to record)")
    return 0 if out.get("overallStatus") == "OK" else 1


async def _run_sync(live_order_id: str, poll: bool, attempts: int) -> int:
    from app.services.live_order_sync import (
        poll_order_status, sync_order_status_from_broker,
    )
    from db.database import init_db
    await init_db()

    api_key, access_token = _creds()
    if poll:
        r = await poll_order_status(
            live_order_id, api_key=api_key, access_token=access_token,
            attempts=attempts)
    else:
        r = await sync_order_status_from_broker(
            live_order_id, api_key=api_key, access_token=access_token)
    print(json.dumps(r, indent=2, default=str))
    return 0 if r.get("result") in ("SYNCED", "NO_CHANGE") else 1


async def _run_recovery(apply: bool) -> int:
    from app.services.live_order_sync import (
        find_in_flight_orders, sync_order_status_from_broker,
    )
    from db.database import init_db
    await init_db()

    in_flight = await find_in_flight_orders()
    print(f"\n--- RESTART RECOVERY: {len(in_flight)} in-flight order(s) ---")
    if not in_flight:
        print("  nothing to recover")
        return 0
    for o in in_flight:
        print(f"  {o['live_order_id']}  status={o['status']}  "
              f"broker_order_id={o['broker_order_id']}  {o['broker_symbol']}")

    if not apply:
        print("\n  (report only — rerun with --apply to broker-confirm each order)")
        return 1

    api_key, access_token = _creds()
    worst = 0
    for o in in_flight:
        r = await sync_order_status_from_broker(
            o["live_order_id"], api_key=api_key, access_token=access_token)
        print(f"  -> {o['live_order_id']}: {r.get('result')} "
              f"{r.get('status')} ({r.get('reason', '')})")
        if r.get("result") not in ("SYNCED", "NO_CHANGE"):
            worst = 1
    return worst


def main() -> int:
    p = argparse.ArgumentParser(
        description="LIVE reconciliation CLI — read-only by default")
    p.add_argument("--report", action="store_true", default=False,
                   help="orderbook/tradebook reconciliation report (default action)")
    p.add_argument("--persist", action="store_true",
                   help="persist the report's blocking state (explicit mutation)")
    p.add_argument("--mark-clean", action="store_true",
                   help="explicitly clear the blocking reconciliation state")
    p.add_argument("--sync-order", metavar="LIVE_ORDER_ID",
                   help="broker-confirmed status sync for one live_order")
    p.add_argument("--poll", metavar="LIVE_ORDER_ID",
                   help="bounded polling sync until terminal state")
    p.add_argument("--attempts", type=int, default=5,
                   help="poll attempts (default 5)")
    p.add_argument("--positions", action="store_true",
                   help="LIVE-7C: orderbook+tradebook+NET POSITION reconciliation")
    p.add_argument("--restart-recovery", action="store_true",
                   help="list in-flight orders (+ --apply to resolve)")
    p.add_argument("--apply", action="store_true",
                   help="with --restart-recovery: actually run the sync")
    args = p.parse_args()

    if args.sync_order:
        return asyncio.run(_run_sync(args.sync_order, poll=False, attempts=1))
    if args.poll:
        return asyncio.run(_run_sync(args.poll, poll=True, attempts=args.attempts))
    if args.positions:
        return asyncio.run(_run_positions(persist=args.persist))
    if args.restart_recovery:
        return asyncio.run(_run_recovery(apply=args.apply))
    return asyncio.run(_run_report(persist=args.persist, mark_clean=args.mark_clean))


if __name__ == "__main__":
    sys.exit(main())
