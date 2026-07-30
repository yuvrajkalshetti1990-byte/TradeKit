"""Premium Forecast Builder (docs/IMPL_PLAN_AI_DECISION_ENGINE.md §3, v1.1).

Pure, deterministic, I/O-free: the caller (phases.py, Phase-4 wiring) resolves
all live inputs (indicative open, Strike-Selection-Master ATM, forecast
self-accuracy) and passes them in. Same inputs ⇒ identical result, always.

Analytical model ONLY — returns PremiumForecastResult, which cannot express a
strategy/BUY/SELL by construction. No LLM. No network. No DB.

Anchor (review Q3 — §3.2a): the OPENING ATM, resolved by the caller from the
09:08 Strike-Selection-Master automation; fallbacks below keep the chain
deterministic and every step flagged:
    opening_atm given            → ATM_FROM_STRIKE_MASTER
    else derived from indicative → ATM_DERIVED_FROM_PREOPEN (half-up step math,
                                   mirroring auto_strike_routes)
    else pack evening ATM        → ATM_STALE_EVENING

Reference premium: when the anchor equals the pack's evening ATM, the observed
market `atmStraddlePrice` is the reference; when the anchor SHIFTED (gap day),
the reference is repriced at the anchor strike from pack spot/IV/DTE so the
premium change compares like-for-like (flag REFERENCE_REPRICED).

Params: in-code defaults below, overridable by an optional "forecast@1"
section in data/ai_rule_params.json (same versioned-file convention as
rules@1; restart to pick up changes).
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

from app.ai_intel.contracts import PremiumForecastResult
from app.ai_intel.forecast.greeks import greeks_from_market

PARAMS_VERSION = "forecast@1"

_DEFAULTS: dict[str, Any] = {
    # §3.5 outlook thresholds (percent of reference premium)
    "expansionThresholdPct": 2.0,
    "contractionThresholdPct": -2.0,
    # §3.4 confidence weights + normalizers
    "weights": {"wSpot": 0.4, "wIv": 0.25, "wData": 0.2, "wHist": 0.15},
    "gapStdNormalizerPts": 200.0,
    "cIvBySource": {"HISTORY": 1.0, "VIX_PROXY": 0.6, "MISSING": 0.4},
    "cDataPenaltyPerMissing": 0.15,
    "cDataFloor": 0.4,
    "cHistUncalibratedPrior": 0.7,
    "confidenceClamp": [0.30, 0.95],
    # pricing
    "dteFloorDays": 2.0 / 24.0,   # 2-hour floor near expiry (§3.2)
    "strikeStepPts": 50.0,        # NIFTY step — mirrors auto_strike_routes
}

_cached_file_params: dict[str, Any] | None = None


def _params_path() -> Path:
    return Path(__file__).resolve().parents[3] / "data" / "ai_rule_params.json"


def load_forecast_params(force_reload: bool = False) -> dict[str, Any]:
    """In-code defaults merged with the optional forecast@1 file section
    (file wins per key). Cached like direction_rules._load_params."""
    global _cached_file_params
    if _cached_file_params is None or force_reload:
        try:
            raw = json.loads(_params_path().read_text(encoding="utf-8"))
            _cached_file_params = raw.get(PARAMS_VERSION, {}) or {}
        except Exception:
            _cached_file_params = {}
    merged = dict(_DEFAULTS)
    merged.update(_cached_file_params)
    return merged


def _nearest_step_half_up(value: float, step: float) -> float:
    """Half-up rounding to the strike grid — mirrors auto_strike_routes'
    ladder math (kept local: importing the routes module would pull the API
    layer into the advisory package)."""
    import math
    return math.floor(value / step + 0.5) * step


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def build_premium_forecast(
    *,
    pack: dict[str, Any],
    indicative_open: float | None = None,
    opening_atm: float | None = None,
    dte_days: float | None = None,
    hist_accuracy: float | None = None,
    params: dict[str, Any] | None = None,
) -> PremiumForecastResult | None:
    """Build the forecast from a pack@1 payload + caller-resolved live inputs.

    dte_days: effective days-to-expiry at the forecast moment (caller owns
    calendar semantics); defaults to the pack's chain.daysToExpiry.
    hist_accuracy: forecast self-accuracy 0-1 from Stage-E history (None until
    >=20 scored forecasts → uncalibrated prior, flagged).

    Fail-closed: returns None when pricing inputs (IV / spot / DTE) are
    unusable — the caller persists the prediction without a forecast.
    """
    p = dict(load_forecast_params())
    if params:
        p.update(params)

    chain = pack.get("chain") or {}
    price = pack.get("price") or {}
    prev_day = price.get("prevDay") or {}
    gap_history = price.get("gapHistory") or []
    missing = list((pack.get("dataQuality") or {}).get("missingComponents") or [])
    flags: list[str] = []

    # ── §3.1 Expected spot open ─────────────────────────────────────────────
    prev_close = prev_day.get("close") or chain.get("spotPrice")
    if indicative_open is not None and float(indicative_open) > 0:
        expected_spot = float(indicative_open)
        spot_source = "PREOPEN_INDICATIVE"
    else:
        if prev_close is None:
            return None  # nothing to anchor a spot estimate on
        gaps = [g.get("gapPts") for g in gap_history if g.get("gapPts") is not None]
        median_gap = float(statistics.median(gaps)) if gaps else 0.0
        if not gaps:
            flags.append("GAP_MODEL_NO_HISTORY")
        expected_spot = float(prev_close) + median_gap
        spot_source = "GAP_MODEL"
        flags.append("GAP_MODEL_FALLBACK")

    # ── §3.2a Anchor strike (opening ATM) ───────────────────────────────────
    pack_atm = chain.get("atmStrike")
    if opening_atm is not None and float(opening_atm) > 0:
        anchor = float(opening_atm)
        anchor_source = "ATM_FROM_STRIKE_MASTER"
    elif indicative_open is not None and float(indicative_open) > 0:
        anchor = _nearest_step_half_up(float(indicative_open), float(p["strikeStepPts"]))
        anchor_source = "ATM_DERIVED_FROM_PREOPEN"
    elif pack_atm is not None:
        anchor = float(pack_atm)
        anchor_source = "ATM_STALE_EVENING"
        flags.append("ATM_STALE_EVENING")
    else:
        return None

    # ── IV inputs ───────────────────────────────────────────────────────────
    atm_iv = chain.get("atmIv") or {}
    iv_ce = atm_iv.get("ceIv") or atm_iv.get("atmIv")
    iv_pe = atm_iv.get("peIv") or atm_iv.get("atmIv")
    if iv_ce is None or iv_pe is None or float(iv_ce) <= 0 or float(iv_pe) <= 0:
        return None  # cannot price without IV — fail-closed
    if atm_iv.get("ceIv") is None or atm_iv.get("peIv") is None:
        flags.append("IV_SINGLE_SOURCE")
    if pack_atm is not None and anchor != float(pack_atm):
        flags.append("ATM_SHIFTED_IV_APPROX")  # pack IV reused at shifted strike (§3.2a)

    # ── DTE ─────────────────────────────────────────────────────────────────
    dte = dte_days if dte_days is not None else chain.get("daysToExpiry")
    if dte is None:
        return None
    dte_eff = max(float(dte), float(p["dteFloorDays"]))
    if float(dte) <= 1.0:
        flags.append("EXPIRY_DAY")

    # ── §3.2 Expected premiums — full BS repricing at the anchor ────────────
    ce = greeks_from_market(expected_spot, anchor, float(iv_ce), dte_eff, "CE")
    pe = greeks_from_market(expected_spot, anchor, float(iv_pe), dte_eff, "PE")
    if ce is None or pe is None:
        return None
    expected_ce, expected_pe = ce["price"], pe["price"]
    expected_combined = round(expected_ce + expected_pe, 2)

    # ── Reference premium (like-for-like at the anchor strike) ──────────────
    spot_ref = chain.get("spotPrice")
    reference: float | None
    if pack_atm is not None and anchor == float(pack_atm) and chain.get("atmStraddlePrice"):
        reference = float(chain["atmStraddlePrice"])  # observed market truth
    elif spot_ref:
        ref_ce = greeks_from_market(float(spot_ref), anchor, float(iv_ce), max(float(dte), float(p["dteFloorDays"])), "CE")
        ref_pe = greeks_from_market(float(spot_ref), anchor, float(iv_pe), max(float(dte), float(p["dteFloorDays"])), "PE")
        reference = round(ref_ce["price"] + ref_pe["price"], 2) if ref_ce and ref_pe else None
        if reference is not None:
            flags.append("REFERENCE_REPRICED")
    else:
        reference = None

    if reference and reference > 0:
        change_pts = round(expected_combined - reference, 2)
        change_pct = round(100.0 * change_pts / reference, 2)
    else:
        change_pts = change_pct = None
        flags.append("NO_REFERENCE_PREMIUM")

    # ── §3.5 Outlook ────────────────────────────────────────────────────────
    if change_pct is None:
        outlook = "NEUTRAL"
    elif change_pct >= float(p["expansionThresholdPct"]):
        outlook = "EXPANSION"
    elif change_pct <= float(p["contractionThresholdPct"]):
        outlook = "CONTRACTION"
    else:
        outlook = "NEUTRAL"

    # ── §3.3 Drivers — first-order attribution at the reference state ───────
    gap_pts = round(expected_spot - float(prev_close), 2) if prev_close else None
    drivers: dict[str, Any] = {
        "gap_pts": gap_pts,
        "iv_used_ce": float(iv_ce),
        "iv_used_pe": float(iv_pe),
        "dte_used": round(dte_eff, 4),
        "vega_effect_pts": 0.0,  # v1: no IV change assumed (§3.3)
        "combined_vega_per_pct": round(ce["vega_per_pct"] + pe["vega_per_pct"], 4),
    }
    if spot_ref and gap_pts is not None:
        ref_ce_g = greeks_from_market(float(spot_ref), anchor, float(iv_ce), max(float(dte), float(p["dteFloorDays"])), "CE")
        ref_pe_g = greeks_from_market(float(spot_ref), anchor, float(iv_pe), max(float(dte), float(p["dteFloorDays"])), "PE")
        if ref_ce_g and ref_pe_g:
            move = expected_spot - float(spot_ref)
            delta_eff = (ref_ce_g["delta"] + ref_pe_g["delta"]) * move
            gamma_eff = 0.5 * (ref_ce_g["gamma"] + ref_pe_g["gamma"]) * move * move
            theta_eff = (ref_ce_g["theta_per_day"] + ref_pe_g["theta_per_day"]) * max(float(dte) - dte_eff, 0.0)
            drivers.update({
                "delta_effect_pts": round(delta_eff, 2),
                "gamma_effect_pts": round(gamma_eff, 2),
                "theta_effect_pts": round(theta_eff, 2),
            })
            if change_pts is not None:
                drivers["attribution_residual_pts"] = round(
                    change_pts - delta_eff - gamma_eff - theta_eff, 2
                )

    # ── §3.4 Forecast confidence — every term computed and recorded ─────────
    w = p["weights"]
    if spot_source == "PREOPEN_INDICATIVE":
        c_spot = 1.0
    else:
        gaps = [g.get("gapPts") for g in gap_history if g.get("gapPts") is not None]
        if len(gaps) >= 2:
            gap_std = float(statistics.pstdev([float(g) for g in gaps]))
            c_spot = 1.0 - min(1.0, gap_std / float(p["gapStdNormalizerPts"]))
        else:
            c_spot, gap_std = 0.5, None
            flags.append("GAP_STD_UNAVAILABLE")
    iv_rank = chain.get("ivRank") or {}
    iv_source = (iv_rank.get("source") or "MISSING").upper()
    c_iv = float(p["cIvBySource"].get(iv_source, p["cIvBySource"]["MISSING"]))
    if iv_source == "VIX_PROXY":
        flags.append("IV_RANK_PROXY")
    c_data = max(float(p["cDataFloor"]), 1.0 - float(p["cDataPenaltyPerMissing"]) * len(missing))
    if hist_accuracy is not None:
        c_hist = _clamp(float(hist_accuracy), 0.0, 1.0)
    else:
        c_hist = float(p["cHistUncalibratedPrior"])
        flags.append("FORECAST_UNCALIBRATED")

    lo, hi = p["confidenceClamp"]
    confidence = _clamp(
        w["wSpot"] * c_spot + w["wIv"] * c_iv + w["wData"] * c_data + w["wHist"] * c_hist,
        float(lo), float(hi),
    )

    return PremiumForecastResult(
        expected_spot_open=round(expected_spot, 2),
        spot_source=spot_source,
        anchor_strike=anchor,
        anchor_source=anchor_source,
        expected_ce_premium=expected_ce,
        expected_pe_premium=expected_pe,
        expected_combined_premium=expected_combined,
        reference_combined_premium=reference,
        premium_change_pts=change_pts,
        premium_change_pct=change_pct,
        premium_outlook=outlook,
        forecast_confidence=round(confidence, 4),
        drivers=drivers,
        confidence_components={
            "cSpot": round(c_spot, 4), "cIv": c_iv, "cData": round(c_data, 4),
            "cHist": round(c_hist, 4), "weights": dict(w),
            "clamp": [float(lo), float(hi)],
        },
        data_flags=flags,
        params_version=PARAMS_VERSION,
    )
