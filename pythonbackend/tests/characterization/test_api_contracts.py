"""Task 13 — API contract snapshots.

Pins the response field-shape (key -> type, nullability) of the hot read
endpoints via FastAPI TestClient. A non-empty diff here is Final-Gate
criterion 9 (no API contract change). Captures the current (no-running-engine)
contract envelope — field names/types are stable regardless of engine state.
"""
from __future__ import annotations
import warnings
warnings.filterwarnings("ignore")
import pytest
from fastapi.testclient import TestClient
from tests.characterization._harness import assert_or_capture, canonicalize_volatile

from main import app  # noqa: E402

HOT = [
    ("strategy_status", "/api/v1/strategy/status"),
    ("table_snapshot", "/api/v1/strategy/table-snapshot?index=NIFTY"),
    ("manual_trades", "/api/v1/manual-trades"),
    ("mtm_summary", "/api/v1/mtm/summary"),
    ("strategy_trades", "/api/v1/strategy/trades?index=NIFTY"),
    ("strategy_pnl", "/api/v1/strategy/pnl?index=NIFTY"),
]


def _shape(o):
    if isinstance(o, dict):
        return {k: _shape(v) for k, v in sorted(o.items())}
    if isinstance(o, list):
        return [_shape(o[0])] if o else []
    return type(o).__name__


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


@pytest.mark.parametrize("name,ep", HOT)
def test_api_contract(client, name, ep):
    r = client.get(ep)
    assert r.status_code == 200, f"{ep} -> {r.status_code}"
    payload = canonicalize_volatile(r.json())
    assert_or_capture(f"contract_{name}", {"status_code": r.status_code, "shape": _shape(payload)})
