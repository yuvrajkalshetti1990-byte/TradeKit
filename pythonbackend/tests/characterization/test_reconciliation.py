"""Task 6 — Candle reconciliation classification characterization.

The full reconciliation is a DB-comparison script (compares live vs restart
candles across audit_ohlc tables) — exercising it end-to-end needs heavy DB
fixtures. Its deterministic CORE is the delta-classification thresholds, which
decide PASS/WARN/FAIL per candle field. This pins those pure functions so a
refactor cannot silently shift the reconciliation thresholds.
"""
from __future__ import annotations
from app.replay.candle_reconciliation import _classify_delta, _worst_class
from tests.characterization._harness import assert_or_capture

# Representative delta inputs spanning the threshold boundaries.
_DELTAS = [None, 0.0, 0.001, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 50.0, -0.01, -1.0, -50.0]


def test_classify_delta_thresholds():
    snap = {str(d): _classify_delta(d) for d in _DELTAS}
    assert_or_capture("reconciliation_classify_delta", snap)


def test_worst_class_combination():
    classes = sorted({_classify_delta(d) for d in _DELTAS})
    snap = {
        "distinct_classes": classes,
        "worst_of_all": _worst_class([_classify_delta(d) for d in _DELTAS]),
        "worst_single_pass": _worst_class([_classify_delta(0.0)]),
    }
    assert_or_capture("reconciliation_worst_class", snap)
