"""Task 3 — Table-snapshot row characterization (via FastAPI TestClient).

The table-snapshot dict-builder lives in strategy_routes.py:get_table_snapshot()
(a route, not a runner method). This registers a replayed runner in the global
_active_runners registry so the route serves real rows, then pins the STABLE
per-strike row structure (label + strikePrice + indicator readiness). Volatile
fields (freshness seconds, snap/render timestamps) are excluded; the row VALUES
themselves are already pinned directly by Tasks 2/4/10.
"""
from __future__ import annotations
import warnings
warnings.filterwarnings("ignore")
import pytest
import app.strategy.strategy_runner as _sr_mod
from app.runtime import registry as _registry
from fastapi.testclient import TestClient
from main import app
from tests.characterization._harness import assert_or_capture


def test_snapshot_rows_via_route(runner_for_scenario):
    sr = runner_for_scenario("high_vol_day")
    sr.replay_session()
    runner = sr._runner
    key = runner.config.index.value
    _registry.register(key, runner)
    try:
        c = TestClient(app)
        r = c.get(f"/api/v1/strategy/table-snapshot?index={key}")
        assert r.status_code == 200
        data = r.json().get("data", {})
        rows = data.get("rows") or data.get("strikes") or []
        # Stable per-row subset (exclude volatile freshness/timestamps).
        stable = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            stable.append({
                "strike": row.get("strike") or row.get("strikeLabel") or row.get("label"),
                "strikePrice": row.get("strikePrice") or row.get("strike_price"),
                "has_indicators": bool(row.get("rsi") is not None or row.get("indicators")),
            })
        snap = {"status": r.json().get("status"), "row_count": len(rows), "rows": stable}
        assert_or_capture("snapshot_rows_high_vol_day", snap)
        assert len(rows) >= 1, "route returned no rows for a registered replayed runner"
    finally:
        _registry.pop(key)
