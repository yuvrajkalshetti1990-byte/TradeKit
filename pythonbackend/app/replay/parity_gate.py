"""
Parity gate — Phase 5.2.

Checks (all on TARGET-date bars; indicators warmed by the warmup window):

  Structural (from data quality)
    candle_count / 0915_candle / offgrid / duplicates

  Indicator reference  (strict 1e-6 vs Pine reference_pine)
    Per field: status, max_abs_delta, first/last_bar_delta, decay_ratio,
    bars_compared, bars_failed_tolerance, affects_signal, notes.
    Recursive RMA/EMA fields are only PASS when strict 1e-6 passes (warmup must
    drive the seed difference to ~0). If strict fails but the delta is decaying,
    status is PARTIAL (not PASS). Non-decaying => FAIL.

  Orchestration (documentation/checklist)
    Live _process_bar order vs replay coverage.

parity_validated is True only if ALL of: data quality OK, structural PASS,
indicator_reference PASS (strict), orchestration PASS. Otherwise False.
"""

from __future__ import annotations

from app.replay.models import (
    FieldParity,
    OrchestrationParity,
    ParityCheck,
    ParityMismatch,
    ParityReport,
    StrikeDataQuality,
)
from app.strategy.constants import INDICATOR_LENGTH, ROC_LENGTH

# replay IndicatorRow attr -> reference_pine series key
_FIELD_MAP = {
    "rsi": "rsi", "roc": "roc", "ema": "ema", "vwma": "vwma", "vwap": "vwap",
    "chop": "chop", "plus_di": "plus_di", "minus_di": "minus_di", "adx": "adx",
    "supertrend": "supertrend_value", "supertrend_direction": "supertrend_direction",
}

# Fields whose seeding is identical between live engine and reference_pine.
_EXACT_SEED_FIELDS = {"rsi", "roc", "vwap", "vwma", "chop"}
_RECURSIVE_SEED_FIELDS = {"ema", "plus_di", "minus_di", "adx", "supertrend", "supertrend_direction"}

# Indicators consumed by proc_signal / regime / mode / trade_type.
_SIGNAL_AFFECTING = {"ema", "vwap", "vwma", "rsi", "plus_di", "minus_di", "roc", "chop", "adx"}

_EXACT_TOL = 1e-6
_MAX_MISMATCHES_RECORDED = 100


def _fold(statuses: list[str]) -> str:
    usable = [s for s in statuses if s != "NOT_ENOUGH_DATA"]
    if not usable:
        return "NOT_ENOUGH_DATA"
    if any(s == "FAIL" for s in usable):
        return "FAIL"
    if any(s in ("PARTIAL", "MISSING") for s in usable):
        return "PARTIAL"
    return "PASS"


def _structural_checks(strike_qualities: list[StrikeDataQuality], expected_bars: int) -> list[ParityCheck]:
    cc, c0915, coff, cdup = [], [], [], []
    for q in strike_qualities:
        if q.skip_reason or q.straddle_candles == 0:
            for lst in (cc, c0915, coff, cdup):
                lst.append("NOT_ENOUGH_DATA")
            continue
        cc.append("PASS" if q.straddle_candles >= expected_bars else "PARTIAL")
        c0915.append("PASS" if q.has_0915_candle else "FAIL")
        coff.append("PASS" if not q.offgrid_timestamps else "FAIL")
        cdup.append("PASS" if not q.duplicate_timestamps else "FAIL")
    usable = [q for q in strike_qualities if not q.skip_reason and q.straddle_candles > 0]
    return [
        ParityCheck("candle_count", _fold(cc),
                    f"expected {expected_bars}; loaded={[q.straddle_candles for q in usable]}", len(usable)),
        ParityCheck("0915_candle", _fold(c0915), "target-day 09:15 IST presence", len(usable)),
        ParityCheck("offgrid", _fold(coff), "off-grid timestamp count must be 0", len(usable)),
        ParityCheck("duplicates", _fold(cdup), "duplicate timestamp count must be 0", len(usable)),
    ]


def _classify_field(attr: str, deltas: list[tuple[int, float]]) -> FieldParity:
    """deltas: list of (bar_index, signed_delta) on target bars, ordered by bar."""
    is_exact = attr in _EXACT_SEED_FIELDS
    fp = FieldParity(
        field=attr,
        field_class="exact_seed" if is_exact else "recursive_seed",
        status="NOT_AVAILABLE",
        bars_compared=len(deltas),
        affects_signal=("true" if attr in _SIGNAL_AFFECTING else "false"),
    )
    if not deltas:
        fp.notes = "no comparable target bars"
        return fp

    ordered = sorted(deltas, key=lambda t: t[0])
    abs_vals = [abs(d) for _, d in ordered]
    fp.max_abs_delta = round(max(abs_vals), 10)
    fp.first_bar_delta = round(ordered[0][1], 10)
    fp.last_bar_delta = round(ordered[-1][1], 10)
    fp.bars_failed_tolerance = sum(1 for v in abs_vals if v > _EXACT_TOL)

    if is_exact:
        fp.status = "PASS" if fp.bars_failed_tolerance == 0 else "FAIL"
        fp.notes = f"exact tol={_EXACT_TOL}; {fp.bars_failed_tolerance}/{len(deltas)} bars exceed tol"
        return fp

    # recursive: decay ratio across quartiles
    q = max(1, len(ordered) // 4)
    early_max = max(abs_vals[:q])
    late_max = max(abs_vals[-q:])
    fp.decay_ratio = round((late_max / early_max), 6) if early_max > 0 else 0.0
    fp.converging = late_max <= early_max
    if fp.bars_failed_tolerance == 0:
        fp.status = "PASS"
        fp.notes = f"strict pass @ {_EXACT_TOL} (warmup closed seed difference)"
    elif fp.converging:
        fp.status = "PARTIAL"
        fp.notes = (
            f"strict 1e-6 not met on {fp.bars_failed_tolerance}/{len(deltas)} bars but DECAYING "
            f"(decay_ratio={fp.decay_ratio}); increase warmup-days to close. NOT a PASS."
        )
    else:
        fp.status = "FAIL"
        fp.notes = (
            f"NON-CONVERGING (decay_ratio={fp.decay_ratio} >= 1) — structural divergence, investigate"
        )
    return fp


def _indicator_reference_check(
    *,
    strikes: list[tuple],   # (label, full_straddle, full_rows, target_start_index)
    ema_length: int,
    vwma_length: int,
    supertrend_factor: float,
    supertrend_period: int,
) -> tuple[ParityCheck, list[FieldParity], dict, list[ParityMismatch]]:
    from parity.reference_pine import compute_reference_series

    field_deltas: dict[str, list[tuple[int, float]]] = {a: [] for a in _FIELD_MAP}
    total_compared = 0
    mismatches: list[ParityMismatch] = []
    strikes_with_data = 0

    for label, full_straddle, full_rows, target_start in strikes:
        if not full_straddle or target_start >= len(full_straddle):
            continue
        strikes_with_data += 1
        ref = compute_reference_series(
            full_straddle, indicator_length=INDICATOR_LENGTH, ema_length=ema_length,
            roc_length=ROC_LENGTH, vwma_length=vwma_length,
            supertrend_factor=supertrend_factor, supertrend_period=supertrend_period,
        )
        for row in full_rows:
            i = row.bar_index
            if i < target_start:
                continue
            for attr, ref_key in _FIELD_MAP.items():
                rep_val = getattr(row, attr)
                ref_series = ref.get(ref_key) or []
                ref_val = ref_series[i] if i < len(ref_series) else None
                if rep_val is None or ref_val is None:
                    continue
                total_compared += 1
                delta = float(rep_val) - float(ref_val)
                field_deltas[attr].append((i, delta))
                if abs(delta) > _EXACT_TOL and len(mismatches) < _MAX_MISMATCHES_RECORDED:
                    mismatches.append(ParityMismatch(
                        strike=label, bar_index=i, field=attr,
                        replay_value=round(float(rep_val), 8),
                        reference_value=round(float(ref_val), 8),
                        delta=round(delta, 8),
                    ))

    field_results = [_classify_field(attr, field_deltas[attr]) for attr in _FIELD_MAP]
    for fp in field_results:
        fp.strikes_compared = strikes_with_data

    indicator_parity = {fp.field: {
        "status": fp.status, "field_class": fp.field_class,
        "max_abs_delta": fp.max_abs_delta, "first_bar_delta": fp.first_bar_delta,
        "last_bar_delta": fp.last_bar_delta, "decay_ratio": fp.decay_ratio,
        "bars_compared": fp.bars_compared, "bars_failed_tolerance": fp.bars_failed_tolerance,
        "affects_signal": fp.affects_signal, "notes": fp.notes,
    } for fp in field_results}

    statuses = [fp.status for fp in field_results if fp.status != "NOT_AVAILABLE"]
    if not statuses:
        overall = "NOT_ENOUGH_DATA"
    elif any(s == "FAIL" for s in statuses):
        overall = "FAIL"
    elif all(s == "PASS" for s in statuses):
        overall = "PASS"
    else:
        overall = "PARTIAL"

    passed = sum(1 for fp in field_results if fp.status == "PASS")
    check = ParityCheck(
        name="indicator_reference",
        status=overall,
        detail=f"strict tol={_EXACT_TOL} on target bars; {passed}/{len(field_results)} fields PASS",
        compared=total_compared,
        mismatched=sum(fp.bars_failed_tolerance for fp in field_results),
    )
    return check, field_results, indicator_parity, mismatches


def run_parity_gate(
    *,
    index: str,
    date: str,
    data_quality_status: str,
    strike_qualities: list[StrikeDataQuality],
    indicator_strikes: list[tuple],   # (label, full_straddle, full_rows, target_start_index)
    orchestration: OrchestrationParity,
    expected_bars: int,
    ema_length: int,
    vwma_length: int,
    supertrend_factor: float,
    supertrend_period: int,
    tolerance: float = _EXACT_TOL,
) -> ParityReport:
    report = ParityReport(index=index, date=date, tolerance=tolerance)

    report.checks.extend(_structural_checks(strike_qualities, expected_bars))

    ind_check, field_results, indicator_parity, mismatches = _indicator_reference_check(
        strikes=indicator_strikes, ema_length=ema_length, vwma_length=vwma_length,
        supertrend_factor=supertrend_factor, supertrend_period=supertrend_period,
    )
    report.checks.append(ind_check)
    report.indicator_fields.extend(field_results)
    report.indicator_parity = indicator_parity
    report.mismatches.extend(mismatches)

    report.orchestration_parity = orchestration
    report.checks.append(ParityCheck(
        name="orchestration", status=orchestration.status,
        detail=f"live _process_bar order vs replay; {sum(1 for s in orchestration.steps if s.status=='MATCH')}/{len(orchestration.steps)} steps MATCH",
    ))

    # Overall parity status across runnable checks
    runnable = [c.status for c in report.checks if c.status != "NOT_ENOUGH_DATA"]
    structural_ok = all(
        c.status == "PASS" for c in report.checks
        if c.name in ("candle_count", "0915_candle", "offgrid", "duplicates")
    )
    if not runnable:
        report.parity_status = "NOT_ENOUGH_DATA"
    elif any(s == "FAIL" for s in runnable):
        report.parity_status = "FAIL"
    elif (data_quality_status == "OK" and structural_ok
          and ind_check.status == "PASS" and orchestration.status == "PASS"):
        report.parity_status = "PASS"
    else:
        report.parity_status = "PARTIAL"

    # parity_validated requires EVERY dimension closed.
    report.parity_validated = (
        report.parity_status == "PASS"
        and data_quality_status == "OK"
        and ind_check.status == "PASS"
        and orchestration.status == "PASS"
    )

    # Next required fixtures / notes
    report.next_required_fixtures.extend([
        f"live DB closed trades for {index} {date} (entry/exit timestamps, exit reasons)",
        "trade-orchestration loop with entry/exit/no-reentry steps (Phase 5.3)",
    ])
    if any(fp.field_class == "recursive_seed" and fp.status == "PARTIAL" for fp in field_results):
        report.next_required_fixtures.append(
            "more warmup-days to drive recursive indicator delta below 1e-6 on the target date"
        )
    if orchestration.status != "PASS":
        report.notes.append(
            "orchestration_parity PARTIAL: entry/exit/no-reentry steps not reproduced in replay "
            "(no trade simulation in 5.2). parity_validated stays False until Phase 5.3."
        )
    if ind_check.status == "PASS":
        report.notes.append("indicator_reference PASS: all fields match Pine reference at 1e-6 on the target date (warmup closed recursive seed gaps).")
    elif ind_check.status == "PARTIAL":
        report.notes.append("indicator_reference PARTIAL: exact fields match at 1e-6; some recursive fields still converging — increase warmup-days.")

    return report
