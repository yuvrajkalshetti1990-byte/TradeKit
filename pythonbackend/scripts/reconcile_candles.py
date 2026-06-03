#!/usr/bin/env python3
"""
Phase 5.3 candle source reconciliation CLI.

Diagnostic-only:
  - production DB opened with SQLite URI mode=ro
  - no production DB writes
  - no StrategyRunner
  - no live websocket
  - no broker order calls
  - no trade simulation or headline P&L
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

from app.replay.candle_reconciliation import ReconcileArgs, run_candle_reconciliation  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 5.3 candle source reconciliation")
    parser.add_argument("--index", default="NIFTY", help="NIFTY | BANKNIFTY | SENSEX")
    parser.add_argument("--date", required=True, help="Target replay date, YYYY-MM-DD")
    parser.add_argument("--warmup-days", type=int, default=0, help="NSE trading-day lookback for REST fetch")
    parser.add_argument("--strike-label", default=None, help="Optional S1..S5 filter")
    parser.add_argument("--timestamp", default=None, help="Optional focused timestamp, HH:MM or ISO; default 09:42")
    parser.add_argument("--output-dir", default=None, help="Override output directory")
    args = parser.parse_args()

    summary = asyncio.run(run_candle_reconciliation(ReconcileArgs(
        index=args.index,
        date=args.date,
        warmup_days=args.warmup_days,
        strike_label=args.strike_label,
        timestamp=args.timestamp,
        output_dir=args.output_dir,
    )))

    report = summary["report"]
    db = report.get("productionDb", {})
    mismatch = report.get("mismatch0942", {})
    print("-- Candle reconciliation complete (Phase 5.3) --")
    print(f"run_id                    : {summary['run_id']}")
    print(f"run_dir                   : {summary['run_dir']}")
    print(f"overall_status            : {report.get('overallStatus')}")
    print(f"live_source               : {report.get('sources', {}).get('live')}")
    print(f"rest_source               : {report.get('sources', {}).get('rest')}")
    print(f"db_open_mode              : {db.get('openMode')}")
    print(f"db_writes_allowed         : {db.get('writesAllowed')}")
    print(f"db_row_counts_unchanged   : {db.get('rowCountsUnchanged')}")
    print(f"bars_compared             : {report.get('summary', {}).get('barsCompared')}")
    print(f"material_mismatches       : {report.get('summary', {}).get('materialMismatches')}")
    print(f"missing_in_rest           : {report.get('summary', {}).get('missingInRest')}")
    print(f"missing_in_live           : {report.get('summary', {}).get('missingInLive')}")
    print(f"09:42_status              : {mismatch.get('status')} ({mismatch.get('likelyCause')})")
    print(f"trade_simulation_trusted  : {report.get('trade_simulation_trusted')}")
    print(f"headline_pnl              : {report.get('headline_pnl')}")
    print("file                      : candle_reconciliation.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
