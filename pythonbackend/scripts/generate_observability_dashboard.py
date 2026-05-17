import asyncio
import json
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.append(os.getcwd())

from db.database import get_db_connection

MARKET_TZ = ZoneInfo("Asia/Kolkata")

async def generate_observability_dashboard():
    print("--- GENERATING OPERATIONAL OBSERVABILITY DASHBOARD ---")
    
    async with get_db_connection() as db:
        # 1. Runtime Integrity
        async with db.execute("SELECT COUNT(*) FROM engine_sessions") as cursor:
            total_sessions = (await cursor.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM engine_sessions WHERE termination_type = 'CRASH_RECOVERY'") as cursor:
            crash_recoveries = (await cursor.fetchone())[0]
            
        # 2. Parity Stats
        async with db.execute("SELECT COUNT(*) FROM shadow_audit_reports") as cursor:
            total_reports = (await cursor.fetchone())[0]
        async with db.execute("SELECT SUM(divergence_count) FROM shadow_audit_reports") as cursor:
            row = await cursor.fetchone()
            total_divergence = row[0] if row[0] is not None else 0
            
        # 3. Timing & Drift
        async with db.execute("SELECT AVG(price_drift) FROM drift_analysis") as cursor:
            row = await cursor.fetchone()
            avg_price_drift = row[0] if row[0] is not None else 0
            
        # 4. Broker Anomalies
        async with db.execute("SELECT COUNT(*) FROM data_quality_logs WHERE event_type = 'CANDLE_REVISION'") as cursor:
            total_revisions = (await cursor.fetchone())[0]
            
        # 5. Lifecycle Reconciliation
        async with db.execute("SELECT COUNT(*) FROM trade_audit_events WHERE event_type = 'SYSTEM_CANCELLATION'") as cursor:
            reconciliation_events = (await cursor.fetchone())[0]

        # 6. Operational Anomalies (New)
        async with db.execute("SELECT COUNT(*) FROM operational_events WHERE event_type = 'RECURSIVE_RESET'") as cursor:
            recursive_resets = (await cursor.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM operational_events WHERE event_type = 'ANCHOR_FAILURE'") as cursor:
            anchor_failures = (await cursor.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM operational_events WHERE event_type = 'SYNTHETIC_MISALIGNMENT'") as cursor:
            alignment_failures = (await cursor.fetchone())[0]

        dashboard_md = f"""# OPERATIONAL OBSERVABILITY DASHBOARD

## 1. System Reliability
- **Total Engine Sessions**: {total_sessions}
- **Crash Recoveries**: {crash_recoveries}
- **Uptime Integrity**: {"✅ 100%" if crash_recoveries == 0 else f"⚠️ {(1 - crash_recoveries/total_sessions)*100:.1f}%"}

## 2. Parity & Execution Metrics
- **Certified Reports**: {total_reports}
- **Total Parity Divergences**: {total_divergence}
- **Avg Execution Price Drift**: {avg_price_drift:.4f} pts
- **Deterministic Sync**: {"✅ SYNCHRONIZED" if total_divergence == 0 else "❌ DESYNC DETECTED"}

## 3. Broker & Data Quality
- **Broker OHLC Revisions**: {total_revisions}
- **Lifecycle Reconciliation Events**: {reconciliation_events}
- **Data Continuity**: {"✅ 100%" if total_revisions == 0 else "⚠️ ANOMALIES DETECTED"}

## 4. Operational Anomalies (Shadow Stability)
- **Recursive State Resets**: {recursive_resets}
- **Session Anchor Failures**: {anchor_failures}
- **Synthetic Alignment Failures**: {alignment_failures}
- **Operational Health**: {"✅ PERFECT" if recursive_resets == 0 and anchor_failures == 0 and alignment_failures == 0 else "⚠️ STABILITY RISKS"}

## 4. Final Assessment
**Phase**: STABILIZATION LOCKDOWN (Shadow Mode)
**Day**: {total_reports} / 30
**Readiness**: {"🟢 PRODUCTION READY (SHADOW)" if total_divergence == 0 and crash_recoveries < 2 else "🔴 STABILIZATION REQUIRED"}

---
*Generated: {datetime.now(MARKET_TZ).strftime("%Y-%m-%d %H:%M:%S")} IST*
"""
        
        path = "reports/OBSERVABILITY_DASHBOARD.md"
        os.makedirs("reports", exist_ok=True)
        with open(path, "w") as f:
            f.write(dashboard_md)
            
        print(f"Dashboard generated: {path}")
        return path

if __name__ == "__main__":
    asyncio.run(generate_observability_dashboard())
