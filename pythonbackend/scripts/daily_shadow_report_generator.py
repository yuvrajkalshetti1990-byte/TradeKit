import json
import asyncio
import argparse
from datetime import datetime, date
import logging
from typing import Dict, List, Any
import sys
import os

# Add parent directory to path to import db modules
sys.path.append(os.getcwd())

from db.database import get_db_connection

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger("DailyReport")

class DailyShadowReportGenerator:
    """
    Generates a daily shadow validation report from database metrics.
    """
    
    def __init__(self, target_date: str):
        self.target_date = target_date
        
    async def generate(self):
        logger.info(f"Generating Daily Shadow Report for {self.target_date}")
        
        async with get_db_connection() as db:
            # 1. Total Bars & Parity % (assuming execution_hashes are used for shadow validation)
            async with db.execute(
                "SELECT COUNT(*) as count FROM audit_logs WHERE date = ?", 
                (self.target_date,)
            ) as cursor:
                row = await cursor.fetchone()
                total_bars = row["count"] if row else 0
                
            # 2. Operational Events
            events = {
                "RECURSIVE_RESET": 0,
                "ANCHOR_FAILURE": 0,
                "SYNTHETIC_MISALIGNMENT": 0,
                "CRASH_RECOVERY": 0
            }
            
            async with db.execute(
                "SELECT event_type, COUNT(*) as count FROM operational_events WHERE substr(timestamp, 1, 10) = ? GROUP BY event_type",
                (self.target_date,)
            ) as cursor:
                rows = await cursor.fetchall()
                for row in rows:
                    if row["event_type"] in events:
                        events[row["event_type"]] = row["count"]
            
            # 3. Drift Analysis (Broker Revisions)
            async with db.execute(
                "SELECT COUNT(*) as count FROM drift_analysis WHERE substr(timestamp, 1, 10) = ?",
                (self.target_date,)
            ) as cursor:
                row = await cursor.fetchone()
                drift_count = row["count"] if row else 0
                
            # 4. First Divergence Timestamp
            async with db.execute(
                "SELECT MIN(timestamp) as first_ts FROM drift_analysis WHERE substr(timestamp, 1, 10) = ?",
                (self.target_date,)
            ) as cursor:
                row = await cursor.fetchone()
                first_divergence = row["first_ts"] if row and row["first_ts"] else "N/A"
            
            report = {
                "date": self.target_date,
                "metrics": {
                    "total_bars": total_bars,
                    "parity_percentage": 100.0 if drift_count == 0 else (max(0, (total_bars - drift_count) / total_bars * 100) if total_bars > 0 else 0),
                    "divergence_count": drift_count,
                    "first_divergence_ts": first_divergence,
                    "recursive_resets": events["RECURSIVE_RESET"],
                    "anchor_failures": events["ANCHOR_FAILURE"],
                    "synthetic_alignment_failures": events["SYNTHETIC_MISALIGNMENT"],
                    "crash_recovery_events": events["CRASH_RECOVERY"]
                },
                "generated_at": datetime.now().isoformat()
            }
            
            # Save to DB
            await db.execute(
                """
                INSERT INTO shadow_audit_reports 
                (date, total_bars, divergence_count, drift_count, recovery_events, report_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.target_date, total_bars, drift_count, drift_count, 
                    events["CRASH_RECOVERY"], json.dumps(report), report["generated_at"]
                )
            )
            await db.commit()
            
            self._print_report(report)
            
    def _print_report(self, report: Dict):
        m = report["metrics"]
        print("\n" + "="*60)
        print(f"DAILY SHADOW VALIDATION REPORT: {report['date']}")
        print("="*60)
        print(f"Total Bars Processed:   {m['total_bars']}")
        print(f"Parity Percentage:      {m['parity_percentage']:.2f}%")
        print(f"Divergence Count:       {m['divergence_count']}")
        print(f"First Divergence @:     {m['first_divergence_ts']}")
        print("-" * 60)
        print(f"Recursive Resets:       {m['recursive_resets']}")
        print(f"Anchor Failures:        {m['anchor_failures']}")
        print(f"Synthetic Misalignment: {m['synthetic_alignment_failures']}")
        print(f"Crash Recovery Events:  {m['crash_recovery_events']}")
        print("="*60 + "\n")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Daily Shadow Report Generator")
    parser.add_argument("--date", default=date.today().isoformat(), help="Target date (YYYY-MM-DD)")
    args = parser.parse_args()
    
    asyncio.run(DailyShadowReportGenerator(args.date).generate())
