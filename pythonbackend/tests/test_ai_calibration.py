"""PR-13 (M4) tests — calibration.py, design §12.7.

Proves the exact threshold ladder (n<30 UNCALIBRATED / 30<=n<60 BINNED /
n>=60 ISOTONIC), the reliability-bin math, Brier score, PAVA monotonicity,
and the async orchestration wired into phases.py (replacing the PR-9/PR-12
hardcoded "UNCALIBRATED" passthrough).
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.ai_intel import calibration as cal


# ── compute_reliability_bins ─────────────────────────────────────────────────

def test_reliability_bins_empty_samples_all_none():
    bins = cal.compute_reliability_bins([])
    assert len(bins) == 5
    assert all(b.n == 0 and b.avg_predicted is None and b.hit_rate is None for b in bins)


def test_reliability_bins_groups_correctly():
    samples = [(0.55, 1), (0.6, 0), (0.85, 1), (0.9, 1)]
    bins = cal.compute_reliability_bins(samples)
    bin_0_4_0_6 = bins[2]  # [0.4, 0.6)
    assert bin_0_4_0_6.n == 1  # only 0.55 falls in [0.4, 0.6) — 0.6 belongs to the NEXT bin
    bin_0_8_1_0 = bins[4]  # [0.8, 1.0]
    assert bin_0_8_1_0.n == 2
    assert bin_0_8_1_0.hit_rate == 1.0


def test_reliability_bins_boundary_value_1_0_included_in_last_bin():
    bins = cal.compute_reliability_bins([(1.0, 1)])
    assert bins[-1].n == 1


# ── compute_brier_score ──────────────────────────────────────────────────────

def test_brier_score_perfect_calibration_is_zero():
    samples = [(1.0, 1), (0.0, 0), (1.0, 1), (0.0, 0)]
    assert cal.compute_brier_score(samples) == pytest.approx(0.0)


def test_brier_score_worst_case_is_one():
    samples = [(1.0, 0), (0.0, 1)]
    assert cal.compute_brier_score(samples) == pytest.approx(1.0)


def test_brier_score_empty_is_none():
    assert cal.compute_brier_score([]) is None


# ── fit_calibration_model: the exact threshold ladder ───────────────────────

def test_fit_below_30_is_uncalibrated():
    samples = [(0.7, 1)] * 29
    model = cal.fit_calibration_model(samples)
    assert model.source == "UNCALIBRATED"
    assert model.n == 29


def test_fit_between_30_and_60_is_binned():
    samples = [(0.7, 1)] * 30 + [(0.7, 0)] * 5
    model = cal.fit_calibration_model(samples)
    assert model.source == "BINNED"
    assert model.n == 35


def test_fit_at_60_or_above_is_isotonic():
    samples = [(0.7, 1)] * 60
    model = cal.fit_calibration_model(samples)
    assert model.source == "ISOTONIC"
    assert model.n == 60
    assert model.isotonic_table is not None


# ── apply_calibration ────────────────────────────────────────────────────────

def test_apply_uncalibrated_is_identity():
    model = cal.fit_calibration_model([(0.7, 1)] * 10)
    assert cal.apply_calibration(0.65, model) == 0.65


def test_apply_binned_uses_bin_hit_rate():
    # 40 samples all with raw confidence 0.75 (bin [0.6, 0.8)) and a 50% hit rate.
    samples = [(0.75, 1)] * 20 + [(0.75, 0)] * 20
    model = cal.fit_calibration_model(samples)
    assert model.source == "BINNED"
    assert cal.apply_calibration(0.75, model) == pytest.approx(0.5)


def test_apply_binned_falls_back_to_raw_for_empty_bin():
    samples = [(0.75, 1)] * 30  # nothing in the [0.0, 0.2) bin
    model = cal.fit_calibration_model(samples)
    assert cal.apply_calibration(0.1, model) == 0.1


def test_apply_isotonic_is_monotone_non_decreasing():
    """The classic PAVA correctness property: a higher raw confidence must
    never map to a LOWER calibrated value."""
    import random
    random.seed(42)
    samples = [(round(random.uniform(0, 1), 2), random.randint(0, 1)) for _ in range(80)]
    model = cal.fit_calibration_model(samples)
    assert model.source == "ISOTONIC"

    raws_sorted = sorted({r for r, _ in samples})
    calibrated = [cal.apply_calibration(r, model) for r in raws_sorted]
    for i in range(1, len(calibrated)):
        assert calibrated[i] >= calibrated[i - 1] - 1e-9


def test_apply_isotonic_empty_table_falls_back_to_raw():
    model = cal.CalibrationModel("ISOTONIC", 60, [], 0.1, None)
    assert cal.apply_calibration(0.6, model) == 0.6


# ── async orchestration: get_calibrated_confidence ──────────────────────────

@pytest_asyncio.fixture
async def ai_db(tmp_path, monkeypatch):
    import db.database as dbase
    import db.ai_models as aim
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_pr13_cal.db")
    await dbase.init_db()
    await aim.ensure_ai_tables()
    return dbase


@pytest.mark.asyncio
async def test_get_calibrated_confidence_none_raw_passes_through(ai_db):
    calibrated, source = await cal.get_calibrated_confidence("NIFTY", None)
    assert calibrated is None
    assert source == "UNCALIBRATED"


@pytest.mark.asyncio
async def test_get_calibrated_confidence_cold_start_is_uncalibrated_passthrough(ai_db):
    calibrated, source = await cal.get_calibrated_confidence("NIFTY", 0.72)
    assert calibrated == 0.72
    assert source == "UNCALIBRATED"


async def _seed_evaluated_prediction(index_name, trading_date, confidence_raw, direction_hit):
    from db.ai_models import insert_prediction, mark_prediction_ready, save_prediction_outcome, transition_prediction
    pid = await insert_prediction({
        "trading_date": trading_date, "index_name": index_name, "phase": 1, "run_seq": 1,
        "trigger_type": "SCHEDULED", "direction": "UP", "confidence_raw": confidence_raw,
        "strategy_rec": "directional CE", "strikes_json": [], "entry_window": "09:15-09:25",
        "rules_output_json": {}, "risk_json": {},
    })
    await mark_prediction_ready(pid)
    await save_prediction_outcome({
        "prediction_id": pid, "direction_hit": direction_hit, "actual_day_direction": "UP",
    })
    await transition_prediction(pid, "EVALUATED", reason="TEST_SEED")


@pytest.mark.asyncio
async def test_get_calibrated_confidence_binned_once_30_sessions_scored(ai_db):
    for i in range(30):
        await _seed_evaluated_prediction("NIFTY", f"2026-01-{i + 1:02d}", 0.75, 1 if i % 2 == 0 else 0)

    calibrated, source = await cal.get_calibrated_confidence("NIFTY", 0.75)
    assert source == "BINNED"
    assert calibrated == pytest.approx(0.5)  # bin's own observed hit rate
