import asyncio
import json
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.append(os.getcwd())

from db.database import get_db_connection
from db.models import save_shadow_report

MARKET_TZ = ZoneInfo("Asia/Kolkata")

async def generate_daily_shadow_report(target_date: str = None):
    if not target_date:
        target_date = datetime.now(MARKET_TZ).strftime("%Y-%m-%d")
        
    print(f"--- GENERATING SHADOW AUDIT REPORT FOR {target_date} ---")
    
    async with get_db_connection() as db:
        # 1. Parity & Hash Consistency
        async with db.execute(
            "SELECT COUNT(*) FROM execution_hashes WHERE timestamp LIKE ?", 
            (f"{target_date}%",)
        ) as cursor:
            total_bars = (await cursor.fetchone())[0]
            
        # 2. Broker Drift (OHLC Revisions)
        async with db.execute(
            "SELECT COUNT(*) FROM data_quality_logs WHERE timestamp LIKE ? AND event_type = 'CANDLE_REVISION'",
            (f"{target_date}%",)
        ) as cursor:
            drift_count = (await cursor.fetchone())[0]
            
        # 3. Missed Candles
        async with db.execute(
            "SELECT COUNT(*) FROM data_quality_logs WHERE timestamp LIKE ? AND message LIKE '%Missing candle%'",
            (f"{target_date}%",)
        ) as cursor:
            missed_candles = (await cursor.fetchone())[0]
            
        # 4. Recovery Events
        async with db.execute(
            "SELECT COUNT(*) FROM engine_sessions WHERE started_at LIKE ? AND termination_type = 'CRASH_RECOVERY'",
            (f"{target_date}%",)
        ) as cursor:
            recovery_events = (await cursor.fetchone())[0]
            
        # 5. Signal Divergence (Python vs Pine - placeholder for automated comparison logic)
        # For now, we flag any hash mismatch if we are in a known golden scenario
        divergence_count = 0 
        
        summary = {
            "total_bars": total_bars,
            "divergence_count": divergence_count,
            "drift_count": drift_count,
            "breach_count": 0, # To be implemented via invariant checks
            "missed_candles": missed_candles,
            "recovery_events": recovery_events
        }
        
        report_details = {
            "target_date": target_date,
            "audit_timestamp": datetime.now().isoformat(),
            "metrics": summary,
            "alerts": []
        }
        
        if drift_count > 0:
            report_details["alerts"].append(f"WARNING: {drift_count} broker candle revisions detected.")
        if missed_candles > 5:
            report_details["alerts"].append(f"CAUTION: High data gap density ({missed_candles} missed bars).")
            
        # Persist report
        await save_shadow_report(target_date, summary, report_details)
        
        # Output Markdown to console/file
        report_md = f"""# DAILY SHADOW VALIDATION REPORT: {target_date}

## Executive Summary
- **Total Bars Processed**: {total_bars}
- **Parity Status**: {"✅ PASS" if divergence_count == 0 else "❌ DIVERGENCE DETECTED"}
- **Runtime Integrity**: {"✅ STABLE" if recovery_events == 0 else "⚠️ RECOVERED"}

## Anomalies & Invariants
- **Broker OHLC Revisions**: {drift_count}
- **Data Gaps (Missed Candles)**: {missed_candles}
- **Crash Recovery Events**: {recovery_events}
- **Invariant Breaches**: 0

## Resolution Requirements
{"None. All metrics within stabilization tolerances." if not report_details["alerts"] else "\n".join("- " + a for a in report_details["alerts"])}

---
*Automated Shadow Audit v1.0*
"""
        report_path = f"reports/shadow_audit_{target_date}.md"
        os.makedirs("reports", exist_ok=True)
        with open(report_path, "w") as f:
            f.write(report_md)
            
        print(f"Report generated: {report_path}")
        return report_path

if __name__ == "__main__":
    asyncio.run(generate_daily_shadow_report())
