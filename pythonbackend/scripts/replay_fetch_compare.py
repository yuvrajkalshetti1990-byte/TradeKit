#!/usr/bin/env python3
"""
Preflight-vs-replay fetch-path comparator CLI — Phase 5.4A diagnostic.

Usage (from pythonbackend/):
    python3 scripts/replay_fetch_compare.py --index NIFTY \
        --date 2026-05-29 --warmup-days 5

Writes fetch_compare_report.json under
data/backtests/fetch_compare_<INDEX>_<DATE>_<TS>/.

Safety: read-only. Never writes strategy_data.db, never places orders,
never opens a live websocket, never touches StrategyRunner.
No trade simulation; no parity gate; only request-vs-response evidence.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

from app.replay.fetch_compare import run_fetch_compare  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Phase 5.4A preflight-vs-replay fetch-path comparator (read-only)"
    )
    parser.add_argument("--index", default="NIFTY", help="NIFTY | BANKNIFTY | SENSEX")
    parser.add_argument("--date", required=True, help="Target date, YYYY-MM-DD")
    parser.add_argument("--warmup-days", type=int, default=0,
                        help="NSE trading-day lookback for the same range used by replay")
    parser.add_argument("--out-root", default=None, help="Override output root dir")
    args = parser.parse_args()

    result = asyncio.run(run_fetch_compare(
        index=args.index, date=args.date,
        warmup_days=args.warmup_days, out_root=args.out_root,
    ))

    print("── Replay fetch-path compare (Phase 5.4A) ──────")
    print(f"run_id   : {result['run_id']}")
    print(f"run_dir  : {result['run_dir']}")
    print(f"root_cause: {result['root_cause_classification']}")
    print(f"next_action: {result['recommended_next_action']}")
    print()
    a = result["preflight_summary"]
    b = result["replay_summary"]
    print(f"{'PATH':<10} {'symbols':>7}  {'ranges':<28}  {'ok':>3}  {'fail':>4}")
    print("─" * 80)
    print(f"{'preflight':<10} {len(a['symbols']):>7}  "
          f"{str(a['date_ranges'][0]) if a['date_ranges'] else '—':<28}  "
          f"{a['success_count']:>3}  {a['fail_count']:>4}")
    print(f"{'replay':<10} {len(b['symbols']):>7}  "
          f"{str(b['date_ranges'][0]) if b['date_ranges'] else '—':<28}  "
          f"{b['success_count']:>3}  {b['fail_count']:>4}")
    print()
    print(f"{'LABEL':<5} {'LEG':<3} {'symMatch':<9} {'p_rows':>6} {'r_rows':>6} "
          f"{'p_0915':>7} {'r_0915':>7}  RESULT  ERROR")
    print("─" * 110)
    for r in result["per_symbol_comparison"]:
        sym_match = "YES" if r.get("symbols_match") else "no"
        p_rows = r.get("preflight_rows", "—")
        rr_rows = r.get("replay_rows", "—")
        p9 = "Y" if r.get("preflight_0915_present") else "n"
        r9 = "Y" if r.get("replay_0915_present") else "n"
        err = r.get("preflight_error") or r.get("replay_error") or ""
        print(f"{r.get('label','?'):<5} {r.get('leg','?'):<3} {sym_match:<9} "
              f"{p_rows:>6} {rr_rows:>6} {p9:>7} {r9:>7}  {r.get('result','?'):<22}  {err[:50]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
