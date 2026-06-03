#!/usr/bin/env python3
"""
Replay data-availability preflight CLI — Phase 5.4A.

Usage (from pythonbackend/):
    python3 scripts/replay_preflight.py --index NIFTY \
        --start-date 2026-05-25 --end-date 2026-05-29 --warmup-days 5

Writes preflight_report.json under data/backtests/preflight_<INDEX>_<TIMESTAMP>/.
Safety: read-only. Never writes strategy_data.db, never places orders,
never opens a live websocket, never touches StrategyRunner. No trade simulation.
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

from app.replay.preflight import run_preflight  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Phase 5.4A replay data-availability preflight (read-only)"
    )
    parser.add_argument("--index", default="NIFTY", help="NIFTY | BANKNIFTY | SENSEX")
    parser.add_argument("--start-date", required=True, help="YYYY-MM-DD inclusive")
    parser.add_argument("--end-date", required=True, help="YYYY-MM-DD inclusive")
    parser.add_argument("--warmup-days", type=int, default=0,
                        help="NSE trading-day lookback for warmup availability probe")
    parser.add_argument("--out-root", default=None, help="Override output root dir")
    args = parser.parse_args()

    result = asyncio.run(run_preflight(
        index=args.index,
        start_date=args.start_date,
        end_date=args.end_date,
        warmup_days=args.warmup_days,
        out_root=args.out_root,
    ))

    print("── Replay preflight (Phase 5.4A) ───────────────")
    print(f"run_id    : {result['run_id']}")
    print(f"run_dir   : {result['run_dir']}")
    print(f"recommended: {result['recommended'] or '(none)'}")
    if result["warnings"]:
        print(f"warnings  : {', '.join(result['warnings'])}")
    print()
    print(f"{'DATE':<12} {'STATUS':<8} {'STR':>3} {'MISS':<14} {'0915':<5} "
          f"{'WARMUP':<8} {'REPL':<5} REASON")
    print("─" * 100)
    for c in result["candidates"]:
        miss = ",".join(c.get("missing_strikes", []))[:14] or "—"
        all_0915 = c.get("has_0915_bar_by_strike", {})
        any_strike_0915 = (all(all_0915.values()) if all_0915 else False)
        zero_str = "all" if any_strike_0915 else ("some" if any(all_0915.values()) else "no")
        warm = c.get("warmup_status", "—")
        rep = "YES" if c.get("recommended_for_replay") else "no"
        reason = c.get("reason", "")[:55]
        print(f"{c['date']:<12} {c['status']:<8} {c['strikes_loaded']:>3} "
              f"{miss:<14} {zero_str:<5} {warm:<8} {rep:<5} {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
