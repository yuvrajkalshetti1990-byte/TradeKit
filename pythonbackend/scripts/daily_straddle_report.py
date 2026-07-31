#!/usr/bin/env python3
"""
Daily Market-Open Straddle Report — CLI wrapper.

Thin entry point for manual / backfill runs of the straddle-report service. The
actual generation + AI-factor snapshot + persistence lives in
`app/services/straddle_report_service.py` (also driven automatically by the
09:20/15:45 auto_schedule hooks). This script just loads the Fyers token and
invokes the service for a given date, persisting one row per index into the
`daily_straddle_reports` table.

Usage:
  cd pythonbackend
  PYTHONPATH=. ../.venv/bin/python scripts/daily_straddle_report.py [--date YYYY-MM-DD]
"""

import argparse
import asyncio
import os
import sys
from datetime import date, datetime
from pathlib import Path

PB_ROOT = Path(__file__).resolve().parents[1]
if str(PB_ROOT) not in sys.path:
    sys.path.insert(0, str(PB_ROOT))
os.chdir(PB_ROOT)

from app.models.fyers_model import load_token  # noqa: E402
from app.services.straddle_report_service import generate_and_persist  # noqa: E402


async def _run(target: date) -> None:
    load_token()
    summary = await generate_and_persist(target)
    print(
        f"Straddle report {summary['date']}: "
        f"written={summary['written']} skipped={summary['skipped']}"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", help="Target date YYYY-MM-DD (defaults to today)")
    args = parser.parse_args()

    tgt = date.today()
    if args.date:
        tgt = datetime.strptime(args.date, "%Y-%m-%d").date()

    asyncio.run(_run(tgt))
