"""Smoke tests for the characterization harness (Task 1).

RED: ModuleNotFoundError before _harness.py exists.
GREEN: after _harness.py is implemented.
"""

from tests.characterization._harness import load_scenario, canonical_json


def test_loads_all_four_golden_scenarios():
    for n in ["gap_up_day", "high_vol_day", "sideways_day", "trending_day"]:
        sc = load_scenario(n)
        assert set(sc) >= {"name", "index", "date", "strikes"}
        assert sc["strikes"]["S3"]


def test_canonical_json_key_order_independent():
    assert canonical_json({"b": 1.0000001, "a": 2}) == canonical_json({"a": 2, "b": 1.0000001})
