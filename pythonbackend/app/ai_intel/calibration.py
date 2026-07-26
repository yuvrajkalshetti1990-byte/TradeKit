"""Confidence calibration (PR-13 / M4) — design §12.7.

"LLM emits raw 0-1; a deterministic calibration layer maps raw->calibrated
via binned reliability over the trailing 60 scored sessions (isotonic once
n >= 60; simple 5-bin before that; UNCALIBRATED badge below n = 30). Brier
score is the headline calibration metric on the scoreboard."

Replaces the `"calibration_source": "UNCALIBRATED"` passthrough that PR-9's
and PR-12's `phases.py` both explicitly comment as temporary ("PR-13 replaces
this passthrough").

Everything here is PURE (bin/fit/apply functions take already-fetched
(confidence_raw, direction_hit) pairs) — `get_calibrated_confidence()` is the
one async orchestration function that reads `db.ai_models.get_calibration_inputs`
and applies the pure fit, mirroring the pure/orchestration split every other
ai_intel module uses.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# design §12.7 thresholds, verbatim.
ISOTONIC_MIN_SESSIONS = 60
BINNED_MIN_SESSIONS = 30
BIN_WIDTH = 0.2  # matches llm/schemas.py's CONFIDENCE_BAND_WIDTH — "5-bin" == 1/0.2


@dataclass(frozen=True)
class ReliabilityBin:
    bin_lo: float
    bin_hi: float
    n: int
    avg_predicted: float | None
    hit_rate: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "binLo": self.bin_lo, "binHi": self.bin_hi, "n": self.n,
            "avgPredicted": self.avg_predicted, "hitRate": self.hit_rate,
        }


def compute_reliability_bins(
    samples: list[tuple[float, int]], bin_width: float = BIN_WIDTH,
) -> list[ReliabilityBin]:
    """5 fixed bins of width 0.2 over [0, 1]. `samples` = [(confidence_raw,
    direction_hit), ...]. Empty bins report n=0, avg/hit_rate=None — never a
    fabricated 0.0 (which would misleadingly read as 'always wrong')."""
    n_bins = round(1.0 / bin_width)
    bins: list[ReliabilityBin] = []
    for i in range(n_bins):
        # round() avoids float drift at bin edges (e.g. 3*0.2 == 0.6000000000000001
        # in raw IEEE-754 arithmetic, which would silently misclassify a
        # confidence value of exactly 0.6 into the wrong bin).
        lo, hi = round(i * bin_width, 10), round((i + 1) * bin_width, 10)
        in_bin = [
            (c, h) for c, h in samples
            if (lo <= c < hi) or (i == n_bins - 1 and c == hi)
        ]
        if not in_bin:
            bins.append(ReliabilityBin(lo, hi, 0, None, None))
            continue
        avg_pred = sum(c for c, _ in in_bin) / len(in_bin)
        hit_rate = sum(h for _, h in in_bin) / len(in_bin)
        bins.append(ReliabilityBin(lo, hi, len(in_bin), avg_pred, hit_rate))
    return bins


def compute_brier_score(samples: list[tuple[float, int]]) -> float | None:
    """Mean squared error between raw confidence and the binary outcome —
    "the headline calibration metric on the scoreboard" (design §12.7)."""
    if not samples:
        return None
    return sum((c - h) ** 2 for c, h in samples) / len(samples)


def _pava_isotonic(sorted_samples: list[tuple[float, int]]) -> list[tuple[float, float]]:
    """Pool-Adjacent-Violators: fits a monotone non-decreasing step function
    from raw confidence (already sorted ascending) to a calibrated hit-rate.
    No external dependency (no scikit-learn in requirements.txt) — this is
    the standard, compact isotonic-regression algorithm, not a novel
    approximation. Returns [(raw_confidence, calibrated_value), ...] pairs,
    one per input sample, monotone in raw_confidence order."""
    # Each "block" starts as one sample; merge adjacent blocks whose average
    # would otherwise violate monotonicity, weighting by block size.
    values = [float(h) for _, h in sorted_samples]
    weights = [1.0] * len(values)
    i = 0
    while i < len(values) - 1:
        if values[i] > values[i + 1]:
            merged = (values[i] * weights[i] + values[i + 1] * weights[i + 1]) / (weights[i] + weights[i + 1])
            merged_w = weights[i] + weights[i + 1]
            values[i:i + 2] = [merged]
            weights[i:i + 2] = [merged_w]
            i = max(i - 1, 0)
        else:
            i += 1
    # Expand blocks back to per-sample values.
    expanded: list[float] = []
    for v, w in zip(values, weights):
        expanded.extend([v] * int(round(w)))
    return [(raw, cal) for (raw, _), cal in zip(sorted_samples, expanded)]


@dataclass(frozen=True)
class CalibrationModel:
    source: str  # "UNCALIBRATED" | "BINNED" | "ISOTONIC"
    n: int
    bins: list[ReliabilityBin]
    brier: float | None
    isotonic_table: list[tuple[float, float]] | None  # only when source == "ISOTONIC"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source, "n": self.n,
            "bins": [b.to_dict() for b in self.bins],
            "brier": self.brier,
        }


def fit_calibration_model(samples: list[tuple[float, int]]) -> CalibrationModel:
    """Pure fit — design's exact threshold ladder: n<30 -> UNCALIBRATED
    (identity passthrough), 30<=n<60 -> BINNED (5-bin reliability lookup),
    n>=60 -> ISOTONIC (PAVA)."""
    n = len(samples)
    bins = compute_reliability_bins(samples)
    brier = compute_brier_score(samples)

    if n < BINNED_MIN_SESSIONS:
        return CalibrationModel("UNCALIBRATED", n, bins, brier, None)

    if n < ISOTONIC_MIN_SESSIONS:
        return CalibrationModel("BINNED", n, bins, brier, None)

    sorted_samples = sorted(samples, key=lambda pair: pair[0])
    isotonic_table = _pava_isotonic(sorted_samples)
    return CalibrationModel("ISOTONIC", n, bins, brier, isotonic_table)


def apply_calibration(raw_confidence: float, model: CalibrationModel) -> float:
    """Map one raw confidence value through the fitted model. UNCALIBRATED
    is an identity passthrough (exactly today's PR-9/PR-12 behavior — no
    regression for the cold-start case). BINNED looks up the bin's observed
    hit_rate (falls back to the raw value if that bin has zero samples —
    an empty bin has nothing to correct with). ISOTONIC interpolates the
    nearest fitted points."""
    if model.source == "UNCALIBRATED":
        return raw_confidence

    if model.source == "BINNED":
        bin_width = BIN_WIDTH
        idx = min(int(raw_confidence / bin_width), len(model.bins) - 1)
        matched = model.bins[idx]
        return matched.hit_rate if matched.hit_rate is not None else raw_confidence

    # ISOTONIC — nearest raw_confidence in the fitted table (small n makes a
    # full interpolation unnecessary; nearest-point is standard PAVA usage
    # for out-of-sample lookups without extra library support).
    table = model.isotonic_table or []
    if not table:
        return raw_confidence
    closest = min(table, key=lambda pair: abs(pair[0] - raw_confidence))
    return closest[1]


async def get_calibrated_confidence(
    index_name: str, raw_confidence: float | None,
) -> tuple[float | None, str]:
    """Async orchestration: fetch the trailing scored sessions, fit, apply.
    Returns (calibrated_value, source_tag). None raw_confidence (a NO_TRADE
    call) passes through as (None, 'UNCALIBRATED') — nothing to calibrate."""
    if raw_confidence is None:
        return None, "UNCALIBRATED"

    from db.ai_models import get_calibration_inputs
    rows = await get_calibration_inputs(index_name)
    samples = [(r["confidence_raw"], int(r["direction_hit"])) for r in rows]

    model = fit_calibration_model(samples)
    calibrated = apply_calibration(raw_confidence, model)
    return calibrated, model.source


async def get_calibration_report(index_name: str) -> dict[str, Any]:
    """The scoreboard's calibration section (design §12.7 + §4.6's Stage E
    reference to 'calibration bins')."""
    from db.ai_models import get_calibration_inputs
    rows = await get_calibration_inputs(index_name)
    samples = [(r["confidence_raw"], int(r["direction_hit"])) for r in rows]
    model = fit_calibration_model(samples)
    return model.to_dict()
