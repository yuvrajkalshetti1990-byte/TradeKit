#!/usr/bin/env python3
"""
Phase 5.1 replay CLI — isolated one-day historical replay lab.

Usage (from pythonbackend/):
    python scripts/run_replay.py --index NIFTY --date 2026-05-27

Writes 6 JSON files under data/backtests/<run_id>/:
    config_snapshot.json, data_quality.json, indicator_replay.json,
    parity_report.json, run_metadata.json, report.json

Safety: read-only. Never writes strategy_data.db, never places orders,
never opens a live websocket, never touches StrategyRunner.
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

from app.replay.replay_runner import run_replay  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 5.2 replay parity lab (isolated, read-only)")
    parser.add_argument("--index", default="NIFTY", help="NIFTY | BANKNIFTY | SENSEX")
    parser.add_argument("--date", required=True, help="Target replay date, YYYY-MM-DD")
    parser.add_argument("--warmup-days", type=int, default=0, help="NSE trading-day lookback for indicator warmup")
    parser.add_argument("--golden", default=None, help="Optional golden scenario JSON path (reserved)")
    parser.add_argument("--out-root", default=None, help="Override output root dir")
    parser.add_argument("--simulate-trades", action="store_true",
                        help="Phase 5.4: generate diagnostic (untrusted) replay trades")
    parser.add_argument("--fill-model", default="SIGNAL_CLOSE", choices=["SIGNAL_CLOSE"],
                        help="Replay fill model (Phase 5.4 supports SIGNAL_CLOSE only)")
    args = parser.parse_args()

    summary = asyncio.run(run_replay(
        index=args.index,
        date=args.date,
        warmup_days=args.warmup_days,
        golden=args.golden,
        out_root=args.out_root,
        simulate_trades=args.simulate_trades,
        fill_model=args.fill_model,
        cli_args={"index": args.index, "date": args.date, "warmup_days": args.warmup_days,
                  "golden": args.golden, "simulate_trades": args.simulate_trades,
                  "fill_model": args.fill_model},
    ))

    print("── Replay complete (Phase 5.2) ─────────────────")
    print(f"run_id                : {summary['run_id']}")
    print(f"run_dir               : {summary['run_dir']}")
    print(f"data_quality          : {summary['data_quality_status']}")
    print(f"warmup_status         : {summary['warmup_status']} (days={summary['warmup_days']}, bars={summary['warmup_bars_total']})")
    print(f"indicator_parity      : {summary['indicator_parity_status']}")
    print(f"orchestration_parity  : {summary['orchestration_parity_status']}")
    print(f"signal_parity         : {summary['signal_parity_status']}")
    print(f"parity_status         : {summary['parity_status']}")
    print(f"parity_validated      : {summary['parity_validated']}")
    print(f"trade_sim_status      : {summary.get('trade_simulation_status')}")
    print(f"trade_sim_trusted     : {summary['trade_simulation_trusted']}")
    print(f"fill_model            : {summary.get('fill_model')}")
    print(f"trades (total/closed/open): {summary.get('total_trades')}/{summary.get('closed_trades')}/{summary.get('open_trades')}")
    print(f"diagnostic_headline_pnl: {summary.get('diagnostic_headline_pnl')}  (NOT trusted)")
    print(f"trade_preview_created : {summary['trade_preview_created']} ({summary['trade_preview_reason']})")
    print(f"strikes_loaded        : {summary['strikes_loaded']}")
    print(f"indicator_bars(target): {summary['indicator_bars_total']}")
    print(f"files                 : {', '.join(summary['files'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
