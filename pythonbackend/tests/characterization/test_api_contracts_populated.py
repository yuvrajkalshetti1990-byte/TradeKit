"""SPEC-3 T2 safety net — FULL (populated) contract snapshots.

The narrow contracts in test_api_contracts.py capture the no-running-engine
envelope only. Per the T1 caveat (progress.md), the populated shapes of
/pnl, /trades and /table-snapshot are WIDER than the no-runner state
(e.g. /pnl gains activeTrades + daily; /table-snapshot gains the full strike
row + engine-status block). Without pinning the populated shape, a T2 refactor
could drop a field that only appears when a runner is registered and no test
would catch it.

This module registers a replayed runner in the global _active_runners registry
(Task-3 pattern) and pins the populated field-shape (key -> type, nullability)
of all three endpoints. Captured on the UNMODIFIED tree, it is the byte-for-byte
gate for the T2 router-thinning refactor.
"""
from __future__ import annotations
import warnings
warnings.filterwarnings("ignore")
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo
import app.strategy.strategy_runner as _sr_mod
from app.runtime import registry as _registry
from fastapi.testclient import TestClient
from main import app
from tests.characterization._harness import assert_or_capture, canonicalize_volatile


def _insert_synthetic_live_trade() -> None:
    """Insert one today-dated ACTIVE source=LIVE trade into the (temp) DB.

    The /trades route filters to source==LIVE AND entry_time startswith today,
    so a registered replay runner alone yields zero rows (replay trades are
    source=BACKFILL on the scenario date). This synthetic row makes the REAL
    current route emit a populated trade-row DTO so its full shape is pinned
    before the T2 extraction.
    """
    from db.database import get_db_connection
    today = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")

    async def _ins():
        async with get_db_connection() as db:
            await db.execute(
                """
                INSERT INTO trades
                (trade_id, index_name, strike_label, strike_price, direction,
                 option_type, entry_price, entry_time, lots, status,
                 current_price, floating_pnl, source, signal_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("CHAR_LIVE_1", "NIFTY", "S3", 23450.0, "SHORT", "CE",
                 100.0, f"{today}T10:00:00", 1, "ACTIVE",
                 102.5, -2.5, "LIVE", "TREND"),
            )
            await db.commit()

    asyncio.run(_ins())


def _shape(o):
    if isinstance(o, dict):
        return {k: _shape(v) for k, v in sorted(o.items())}
    if isinstance(o, list):
        return [_shape(o[0])] if o else []
    return type(o).__name__


POPULATED = [
    ("trades", "/api/v1/strategy/trades"),
    ("pnl", "/api/v1/strategy/pnl"),
    ("table_snapshot", "/api/v1/strategy/table-snapshot"),
]


def test_populated_contracts_via_registered_runner(runner_for_scenario):
    sr = runner_for_scenario("high_vol_day")
    sr.replay_session()
    _insert_synthetic_live_trade()
    runner = sr._runner
    key = runner.config.index.value
    _registry.register(key, runner)
    try:
        c = TestClient(app)
        for name, ep in POPULATED:
            r = c.get(f"{ep}?index={key}")
            assert r.status_code == 200, f"{ep} -> {r.status_code}"
            payload = canonicalize_volatile(r.json())
            assert_or_capture(
                f"contract_populated_{name}",
                {"status_code": r.status_code, "shape": _shape(payload)},
            )
    finally:
        _registry.pop(key)
