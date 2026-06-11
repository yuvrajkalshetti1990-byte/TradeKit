#!/usr/bin/env python3
"""
Replay-2 — One-week diagnostic replay batch CLI wrapper (replay lab only).

The batch logic lives in app.replay.weekly_replay.run_weekly_diagnostic_replay so
it can be shared with the Backtest Lab route (Replay-3). This file is a thin CLI
wrapper — its behavior is unchanged from the original script.

Usage (from pythonbackend/):
    python scripts/run_weekly_diagnostic_replay.py \
        --index NIFTY --start-date 2026-05-25 --end-date 2026-05-29

Output:
    data/backtests/weekly_<index>_<start>_<end>_<timestamp>/
        weekly_report.json
        replay_<index>_<date>_<ts>/...   (one per replayed trading day)

Safety: read-only. NIFTY only. trade_simulation_trusted=false, headline_pnl=null.
SENSEX/BSE holiday logic is deliberately NOT implemented in this phase.

DOES NOT: start the live engine, open a websocket, place broker orders, mutate
StrategyRunner/config, or write to production DB tables.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

# Ensure pythonbackend/ is on sys.path so `app.*` imports resolve when run as a script.
_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

from app.replay.weekly_replay import run_weekly_diagnostic_replay  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Replay-2 one-week diagnostic replay batch (isolated, read-only, NIFTY only)"
    )
    parser.add_argument("--index", default="NIFTY", help="NIFTY only in this phase")
    parser.add_argument("--start-date", required=True, help="YYYY-MM-DD (inclusive)")
    parser.add_argument("--end-date", required=True, help="YYYY-MM-DD (inclusive)")
    parser.add_argument("--expiry-mode", default="CURRENT_WEEKLY",
                        choices=["CURRENT_WEEKLY", "NEXT_WEEKLY", "MONTHLY", "CUSTOM"])
    parser.add_argument("--reference-source", default="REST_INDEX_QUOTE_HISTORY",
                        choices=["AUTO", "REST_INDEX_QUOTE_HISTORY",
                                 "LIVE_RECORDED_INDEX_QUOTE", "MANUAL_REFERENCE"])
    parser.add_argument("--allow-degraded", action="store_true",
                        help="Proceed with a date even if some CE/PE symbols are missing")
    parser.add_argument("--warmup-days", type=int, default=0,
                        help="NSE trading-day lookback for indicator warmup per day")
    parser.add_argument("--out-root", default=None, help="Override output root dir")
    args = parser.parse_args()

    report = asyncio.run(run_weekly_diagnostic_replay(
        index=args.index, start_date=args.start_date, end_date=args.end_date,
        expiry_mode=args.expiry_mode, reference_source=args.reference_source,
        allow_degraded=args.allow_degraded, warmup_days=args.warmup_days,
        out_root=args.out_root,
    ))

    print("── Weekly diagnostic replay complete (Replay-2) ──")
    print(f"run_id   : {report['runId']}")
    print(f"run_dir  : {report['runDir']}")
    if report.get("errorCode"):
        print(f"ERROR    : {report['errorCode']} — {report.get('errorMessage')}")
        return 1
    s = report["summary"]
    print(f"trading  : {s['tradingDays']}  passed={s['passedDays']} "
          f"failed={s['failedDays']} skipped={s['skippedDays']}")
    print(f"trades   : {s['totalTrades']}  diagnosticPnl={s['diagnosticPnl']} (NOT trusted)")
    print(f"trusted  : {report['tradeSimulationTrusted']}  headlinePnl={report['headlinePnl']}")
    if s["blockingIssues"]:
        print(f"blocking : {s['blockingIssues']}")
    print("\nPer-day:")
    for d in report["days"]:
        print(f"  {d['date']} {d['sessionStatus']:<11} money={d.get('moneynessStatus'):<7} "
              f"replay={d.get('replayStatus'):<7} atm={d.get('atm')} "
              f"trades={d.get('tradesCount')} pnl={d.get('diagnosticPnl')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
