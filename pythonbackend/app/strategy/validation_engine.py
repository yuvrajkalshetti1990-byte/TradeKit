"""
Validation Engine — Read-only telemetry aggregation for operational visibility.
"""

from __future__ import annotations
import logging
import json
from datetime import datetime
from typing import Any
import pandas as pd

from db.database import get_db_connection
from app.strategy.types import IndexType
from app.strategy.utils import is_valid_market_session, MARKET_TZ
from app.strategy.schemas import (
    ValidationTelemetryResponse, 
    TelemetrySummary, 
    TelemetryIntegrity, 
    TelemetryRegime, 
    TelemetryBadges
)

logger = logging.getLogger(__name__)

async def get_validation_metrics(index_name: str) -> dict[str, Any]:
    """
    Aggregate validation metrics from existing database tables.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
    today = datetime.now(IST).strftime("%Y-%m-%d")

    async with get_db_connection() as db:
        # 7. ADD DETERMINISTIC AUDIT LOGGING (Binary classification breakdown)
        async with db.execute("SELECT COUNT(*) FROM trades WHERE index_name = ?", (index_name,)) as cursor:
            raw_count = (await cursor.fetchone())[0]
            
        async with db.execute("SELECT origin_type, COUNT(*) FROM trades WHERE index_name = ? AND date = ? GROUP BY origin_type", (index_name, today)) as cursor:
            origin_counts = {row[0]: row[1] for row in await cursor.fetchall()}
            
        async with db.execute("SELECT resolution_type, COUNT(*) FROM trades WHERE index_name = ? AND date = ? GROUP BY resolution_type", (index_name, today)) as cursor:
            resolution_counts = {row[0] if row[0] else 'OPEN': row[1] for row in await cursor.fetchall()}

        logger.info(f"TELEMETRY AUDIT for {index_name} on {today}:")
        logger.info(f"  - Total Trades (All Time): {raw_count}")
        logger.info(f"  - Today's Origins: {origin_counts}")
        logger.info(f"  - Today's Resolutions: {resolution_counts}")

        # 1. Daily Summary (SIGNAL ORIGIN ONLY)
        # Get all trades for the index FOR TODAY and ONLY LIVE source and ONLY SIGNAL origin
        async with db.execute(
            """
            SELECT * FROM trades 
            WHERE index_name = ? AND date = ? AND source = 'LIVE' 
            AND origin_type = 'SIGNAL'
            ORDER BY entry_time DESC
            """,
            (index_name, today)
        ) as cursor:
            rows = await cursor.fetchall()
            trades = [dict(row) for row in rows]

        # Get System Events separately
        async with db.execute(
            """
            SELECT resolution_type, COUNT(*) as count 
            FROM trades 
            WHERE index_name = ? AND date = ? 
            AND resolution_type IS NOT NULL AND resolution_type != 'CLOSED'
            GROUP BY resolution_type
            """,
            (index_name, today)
        ) as cursor:
            sys_rows = await cursor.fetchall()
            system_events = {row[0]: row[1] for row in sys_rows}

        # Initialize canonical response container
        response = ValidationTelemetryResponse(
            status="Active" if trades else "No data",
            system_events=system_events
        )

        # LIVE-26 — runtime truth reused from existing authorities (no recomputation):
        #   invariant_breach ← runner.invariant_breach (memory/DB state divergence,
        #                      same flag /strategy/status exposes — LIVE-24 chain)
        #   stale data       ← runner.tick_feed_status() (same worst-tick-age source
        #                      as /market-data/health tickFeed.worstTickAgeSec)
        invariant_breach = False
        stale_age: float | None = None
        stale_count = 0
        stale_status = "UNKNOWN"
        try:
            from app.strategy.strategy_runner import get_runner
            runner = get_runner(IndexType(index_name))
            invariant_breach = bool(getattr(runner, "invariant_breach", False))
            if runner is not None and runner.state.engine_running:
                feed = runner.tick_feed_status()
                stale_age = feed.get("worst_tick_age_sec")
                stale_count = len(feed.get("stale_symbols") or [])
                if stale_age is not None:
                    stale_status = ("HEALTHY" if stale_age <= 60
                                    else "WARNING" if stale_age <= 300 else "CRITICAL")
        except Exception:
            logger.warning("Telemetry runtime facts unavailable; reporting UNKNOWN.", exc_info=True)

        response.summary.invariant_breach = invariant_breach
        response.integrity.stale_data = stale_count
        response.integrity.stale_data_age_sec = stale_age
        response.integrity.stale_data_status = stale_status
        response.badges.data_healthy = stale_status == "HEALTHY"

        if not trades:
            logger.warning(f"No trades found for {index_name}, returning safe default telemetry contract.")
            return response.serialize()

        df = pd.DataFrame(trades)
        if 'realized_pnl' not in df.columns:
            logger.error(f"SCHEMA BREACH: 'realized_pnl' column missing in trades table for {index_name}!")
            df['pnl'] = 0.0
        else:
            df['pnl'] = pd.to_numeric(df['realized_pnl'], errors='coerce').fillna(0)
            
        df['entry_dt'] = pd.to_datetime(df['entry_time'], format='ISO8601')
        
        wins = df[df['pnl'] > 0]
        losses = df[df['pnl'] < 0]
        total_pnl = df['pnl'].sum()
        win_rate = (len(wins) / len(df)) * 100 if len(df) > 0 else 0
        
        gp = wins['pnl'].sum()
        gl = abs(losses['pnl'].sum())
        profit_factor = (gp / gl) if gl > 0 else (gp if gp > 0 else 0)

        # 2. Engine Integrity
        # Duplicate Entries: multiple trades for same strike/direction in same minute
        async with db.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT entry_time, strike_label, direction, COUNT(*) as c 
                FROM trades 
                WHERE index_name = ? AND date = ? AND source = 'LIVE' AND origin_type = 'SIGNAL'
                GROUP BY entry_time, strike_label, direction 
                HAVING c > 1
            )
            """, (index_name, today)
        ) as cursor:
            row = await cursor.fetchone()
            duplicate_count = row[0] if row else 0

        # Restart Events: looking for initialization/rehydration logs
        async with db.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE index_name = ? AND date = ? AND decision LIKE '%Initialization%'",
            (index_name, today)
        ) as cursor:
            row = await cursor.fetchone()
            restart_count = row[0] if row else 0

        # Drift Alerts: entries in drift_analysis with non-zero drift
        async with db.execute(
            "SELECT COUNT(*) FROM drift_analysis d JOIN trades t ON d.trade_id = t.trade_id WHERE t.index_name = ? AND t.date = ? AND (d.price_drift > 0.01 OR ABS(d.time_drift_sec) > 1)",
            (index_name, today)
        ) as cursor:
            row = await cursor.fetchone()
            drift_alerts = row[0] if row else 0

        # 3. Regime Breakdown
        regime_stats = {}
        if 'signal_type' in df:
            for stype in df['signal_type'].unique():
                if not stype: continue
                sub = df[df['signal_type'] == stype]
                regime_stats[stype] = {
                    "pnl": round(sub['pnl'].sum(), 2),
                    "trades": len(sub),
                    "win_rate": round((len(sub[sub['pnl'] > 0]) / len(sub)) * 100, 1)
                }

        # Session Breakdown
        df['hour'] = df['entry_dt'].dt.hour
        df['session'] = df['hour'].apply(lambda h: 'Morning' if h < 12 else 'Afternoon')
        session_stats = {
            "Morning": {
                "pnl": round(df[df['session'] == 'Morning']['pnl'].sum(), 2),
                "trades": len(df[df['session'] == 'Morning'])
            },
            "Afternoon": {
                "pnl": round(df[df['session'] == 'Afternoon']['pnl'].sum(), 2),
                "trades": len(df[df['session'] == 'Afternoon'])
            }
        }

        # 4. Status Badges logic
        badges = {
            "pine_match": drift_alerts == 0,
            "restart_safe": restart_count < 5, # Threshold for warning
            "duplicate_free": duplicate_count == 0,
            "data_healthy": True # Placeholder
        }

        # Calculate max drawdown
        df_sorted = df.sort_values('entry_dt')
        df_sorted['cum_pnl'] = df_sorted['pnl'].cumsum()
        df_sorted['peak'] = df_sorted['cum_pnl'].cummax()
        df_sorted['dd'] = df_sorted['peak'] - df_sorted['cum_pnl']
        max_dd = df_sorted['dd'].max()

        # 5. Apply Market Session Filtering to Operator Metrics
        # Operator metrics should ONLY count trades in valid market sessions
        market_session_df = df[df['entry_dt'].apply(is_valid_market_session)]
        
        active_trades_count = len(market_session_df[market_session_df['status'] == 'ACTIVE'])
        closed_trades_count = len(market_session_df[market_session_df['status'] == 'CLOSED'])
        cancelled_trades_count = len(market_session_df[market_session_df['status'] == 'CANCELLED'])

        # Populate canonical response sections
        response.summary = TelemetrySummary(
            net_pnl=round(market_session_df['pnl'].sum(), 2) if not market_session_df.empty else 0.0,
            win_rate=round((len(market_session_df[market_session_df['pnl'] > 0]) / len(market_session_df)) * 100, 1) if not market_session_df.empty else 0.0,
            profit_factor=round(profit_factor, 2), # PF uses all trades for risk visibility
            signal_trades_today=len(market_session_df),
            active_signal_trades=active_trades_count,
            closed_signal_trades=closed_trades_count,
            cancelled_signal_trades=cancelled_trades_count,
            max_drawdown=round(max_dd, 2),
            invariant_breach=invariant_breach
        )

        response.integrity = TelemetryIntegrity(
            duplicates=duplicate_count,
            restarts=restart_count,
            drift_alerts=drift_alerts,
            stale_data=stale_count,
            stale_data_age_sec=stale_age,
            stale_data_status=stale_status
        )

        response.regime = TelemetryRegime(
            by_type=regime_stats,
            by_session=session_stats
        )

        response.badges = TelemetryBadges(
            pine_match=drift_alerts == 0,
            restart_safe=restart_count < 5,
            duplicate_free=duplicate_count == 0,
            data_healthy=stale_status == "HEALTHY"
        )

        return response.serialize()
