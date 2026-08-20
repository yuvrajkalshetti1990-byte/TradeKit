"""Opening Move Strike — PURE math. Zero I/O, zero awaits, zero broker calls.

Estimates, per S1–S5 candidate option, the first-minute (09:15:00–09:16:00)
premium response to the AI's directional call, and produces two INDEPENDENT
rankings:

  RANK 1 — MAX MOVEMENT:   expected absolute favorable premium move.
  RANK 2 — RISK-ADJUSTED:  favorable move vs adverse move + spread/liquidity.

The rankings are never combined and no preference between them is encoded —
which one is trustworthy is decided from captured outcomes (/scorecard), not
by this module.

P10/P15 are MODEL ESTIMATES, not calibrated probabilities. Every consumer must
label them UNCALIBRATED until realized 1-minute hit frequencies have been
compared against them over the observation window.

Moneyness/distance-from-ATM has no separate adjustment factor: delta and gamma
already encode it fully; degenerate deep-OTM candidates are handled by the
DELTA_TOO_SMALL flag and the p10 viability floor.

Unit conventions (must match app/ai_intel/forecast/greeks.py):
  delta unitless; gamma per spot-point²; theta_per_day premium-pts per calendar
  day; vega_per_pct premium-pts per 1 IV percentage point.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

_PARAMS_FILE = "opening_move_params.json"

# 252 trading days × 375 session minutes = 94,500 trading minutes per year.
_TRADING_MINUTES_PER_YEAR = 94_500.0

DEFAULT_PARAMS: dict[str, Any] = {
    "version": "omv1",
    "openVolMultiplier": 2.0,     # first-minute realized vol vs average minute
    "driftFrac": 0.5,             # mu = confidence * driftFrac * sigma
    "gapBeta": 0.10,
    "gapCapFrac": 0.3,
    "levelProximityPts": 10.0,
    "levelDampener": 0.8,
    "mfeExpectFactor": 0.7979,    # E[max of driftless BM over window] = sigma*sqrt(2/pi)
    "confMin": 0.55,
    "relIvPenaltyThreshold": 1.15,
    "relIvPenalty": 0.9,
    "defaultSpreadFracOfPremium": 0.05,
    "defaultSpreadFloorPts": 0.5,
    "dteIntradayFraction": 0.75,  # expiry-day guard: dte_eff = days + this
    "pViableFloor": 0.02,
    "observationSessions": 10,    # observation-only window: record everything, recommend nothing
    # Fyers documents that IV/Greeks/OI-change may not refresh while the market
    # is closed, so a pre-open chain read cannot be assumed live. The chain is
    # still called (it is the richest per-strike source and pre-open it carries
    # the PREVIOUS session's values, which is exactly the baseline we want), but
    # it is labelled PREV_SESSION unless freshness is empirically proven. Flip
    # this only once the recorded freshness evidence justifies it.
    "useLiveChainGreeks": False,
    # Chain LTP within this many points of the previous-session close is treated
    # as proof the chain did NOT refresh.
    "chainStaleEpsilonPts": 0.05,
}

_cached_params: dict[str, Any] | None = None

# ── Information boundary ─────────────────────────────────────────────────────
# Categories an input can belong to. The prediction may consume the first two
# ONLY; anything observed after the freeze instant is validation data.
CAT_PREMARKET_TODAY = "PREMARKET_TODAY"   # today, before the freeze (pre-open NIFTY state)
CAT_PREV_SESSION = "PREV_SESSION"         # last completed session (option sensitivities)
CAT_DERIVED = "DERIVED"                   # computed from the above, no new information


@dataclass
class InputRecord:
    """One consumed input, with the provenance needed to audit the boundary."""
    name: str
    value: Any
    source: str
    as_of: str | None          # ISO8601 instant the value was true at
    category: str
    accepted: bool
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value if _is_jsonable(self.value) else str(self.value),
            "source": self.source,
            "asOf": self.as_of,
            "category": self.category,
            "accepted": self.accepted,
            "stamped": self.as_of is not None,
            "note": self.note,
        }


def _is_jsonable(v: Any) -> bool:
    return v is None or isinstance(v, (str, int, float, bool, list, dict))


@dataclass
class InformationSet:
    """Provenance ledger enforcing the pre-open information boundary.

    Every input the prediction consumes is recorded with its source and the
    instant the value was true at. Anything stamped AFTER `freeze_at` is
    REFUSED — the prediction must be reproducible from information that
    existed at the freeze, and post-open data belongs to validation only.

    An input whose source cannot stamp a time is accepted but recorded with
    `stamped=false`, so the audit shows exactly which values carry no proof
    rather than silently implying they were verified.
    """
    freeze_at: datetime
    records: list[InputRecord] = field(default_factory=list)

    def record(self, name: str, value: Any, *, source: str, category: str,
               as_of: datetime | str | None = None, note: str | None = None) -> Any:
        """Record an input and return it, or return None if it breaches the
        boundary (the caller then treats it as unavailable)."""
        iso = as_of.isoformat() if isinstance(as_of, datetime) else as_of
        accepted = True
        breach = False
        if isinstance(as_of, datetime) and as_of > self.freeze_at:
            accepted = False
            breach = True
            note = (note + " | " if note else "") + "POST_FREEZE_REJECTED"
        self.records.append(InputRecord(
            name=name, value=value, source=source, as_of=iso,
            category=category, accepted=accepted, note=note,
        ))
        return None if breach else value

    @property
    def violations(self) -> list[str]:
        return [r.name for r in self.records if not r.accepted]

    @property
    def unstamped(self) -> list[str]:
        return [r.name for r in self.records if r.accepted and r.as_of is None]

    def sources_used(self) -> list[str]:
        seen: list[str] = []
        for r in self.records:
            if r.accepted and r.source not in seen:
                seen.append(r.source)
        return seen

    def to_payload(self) -> dict[str, Any]:
        return {
            "freezeAt": self.freeze_at.isoformat(),
            "inputs": [r.to_dict() for r in self.records],
            "boundaryViolations": self.violations,
            "unstampedInputs": self.unstamped,
            "sourcesUsed": self.sources_used(),
        }


# ── Implied volatility (European) ────────────────────────────────────────────
DEFAULT_RATE = 0.07


def european_price_floor(side: str, spot: float, strike: float, t: float,
                         rate: float = DEFAULT_RATE) -> float:
    """Arbitrage-free lower bound for a EUROPEAN option.

    NIFTY options cannot be exercised early, so a put's floor is the DISCOUNTED
    strike minus spot, K·e^(-rT) − S — not the undiscounted K − S. A deep-ITM
    put legitimately trades below K − S because the holder only receives K at
    expiry.
    """
    discounted_k = strike * math.exp(-rate * t)
    if side == "PE":
        return max(discounted_k - spot, 0.0)
    return max(spot - discounted_k, 0.0)


def implied_vol(spot: float | None, strike: float | None, price: float | None,
                days_to_expiry: float | None, side: str,
                rate: float = DEFAULT_RATE) -> float | None:
    """European implied volatility, in PERCENT, by bisection. None when the
    price is genuinely unsolvable (at or below the arbitrage-free floor).

    Deliberately NOT app.models.indicator_model.calc_implied_volatility: that
    shared helper guards on the AMERICAN intrinsic
    (`max(strike - spot, 0)` for a put), so it rejects perfectly valid deep-ITM
    European put prices and returns 0. Observed on prod 2026-08-20: 24400 PE at
    154.00 against spot 24231.85 has a real IV of 4.76% (floor 141.26, so 12.74
    points of true time value), yet the shared helper returned 0 and the leg —
    the highest-delta candidate in the ladder, exactly what MAX MOVEMENT ranks
    first — silently vanished from the ranking.

    Bisection rather than Newton: no vega-blowup or divergence on deep ITM/OTM
    legs, and a hard bracket means it either converges or honestly returns None.
    """
    if not spot or not strike or not price or price <= 0:
        return None
    if not days_to_expiry or days_to_expiry <= 0:
        return None
    t = float(days_to_expiry) / 365.0
    floor = european_price_floor(side, float(spot), float(strike), t, rate)
    if price <= floor:
        return None  # at/below the arbitrage bound — no volatility explains it

    from app.ai_intel.forecast.greeks import bs_call_price, bs_put_price
    pricer = bs_put_price if side == "PE" else bs_call_price

    lo, hi = 1e-6, 5.0
    if pricer(spot, strike, t, hi, rate) < price:
        return None  # beyond 500% vol — not a believable quote
    for _ in range(120):
        mid = (lo + hi) / 2.0
        if pricer(spot, strike, t, mid, rate) < price:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2.0 * 100.0, 2)


# ── Option descriptive maths (pure) ──────────────────────────────────────────
def intrinsic_value(side: str, strike: float, spot: float) -> float:
    return max(0.0, spot - strike) if side == "CE" else max(0.0, strike - spot)


def extrinsic_value(side: str, strike: float, spot: float, premium: float | None) -> float | None:
    if premium is None:
        return None
    return round(premium - intrinsic_value(side, strike, spot), 2)


def classify_moneyness(side: str, strike: float, spot: float, atm_strike: float | None = None) -> str:
    """ITM / ATM / OTM. ATM is the ladder's own ATM strike when known — never
    inferred by rounding the spot (Architecture Law #6 keeps ATM authoritative)."""
    if atm_strike is not None and float(strike) == float(atm_strike):
        return "ATM"
    if side == "CE":
        return "ITM" if spot > strike else "OTM"
    return "ITM" if spot < strike else "OTM"


def _params_path() -> Path:
    from app.config import DATA_DIR
    base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[2] / "data"
    return base / _PARAMS_FILE


def load_params(force_reload: bool = False) -> dict[str, Any]:
    """DEFAULT_PARAMS overlaid with data/opening_move_params.json if present.
    Cached after first read (versioned ops-edited file; restart to reload)."""
    global _cached_params
    if _cached_params is not None and not force_reload:
        return _cached_params
    params = dict(DEFAULT_PARAMS)
    try:
        raw = json.loads(_params_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            params.update(raw)
    except (OSError, ValueError):
        pass
    _cached_params = params
    return params


def _phi(x: float) -> float:
    """Standard normal CDF via erf (stdlib only)."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def sigma_1m_pts(spot: float, iv_pct: float, params: dict[str, Any]) -> float:
    """1-standard-deviation NIFTY move (points) for the opening minute."""
    return spot * (iv_pct / 100.0) / math.sqrt(_TRADING_MINUTES_PER_YEAR) * float(
        params["openVolMultiplier"]
    )


def expected_move_1m(
    direction: str,
    confidence: float,
    sigma: float,
    gap_pts: float | None,
    prev_day_levels: dict[str, float] | None,
    spot_ref: float,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Expected favorable NIFTY drift for the first minute, in the favorable
    coordinate (positive = moving the predicted way). May be negative when a
    large gap opposes the direction — probabilities handle that honestly."""
    flags: list[str] = []
    mu = confidence * float(params["driftFrac"]) * sigma

    sign = 1.0 if direction == "UP" else -1.0
    if gap_pts is None:
        flags.append("GAP_UNAVAILABLE")
    elif gap_pts != 0.0:
        gap_term = min(float(params["gapBeta"]) * abs(gap_pts),
                       float(params["gapCapFrac"]) * sigma)
        mu += gap_term if (gap_pts * sign) > 0 else -gap_term

    # Support/resistance from the previous session. Only these two named levels
    # are consulted — the dict may also carry provenance keys (asOf) and other
    # non-numeric metadata, which must never be treated as a price.
    levels = prev_day_levels or {}
    named = [levels.get("resistance"), levels.get("support")]
    numeric = [float(x) for x in named if isinstance(x, (int, float))]
    if numeric:
        # A level sitting just ahead in the favorable path dampens the expected
        # push through it.
        prox = float(params["levelProximityPts"])
        for level in numeric:
            ahead = (level - spot_ref) * sign
            if 0.0 < ahead <= prox:
                mu *= float(params["levelDampener"])
                flags.append("LEVEL_DAMPENED")
                break
    else:
        flags.append("LEVELS_UNAVAILABLE")

    return {"muFavPts": mu, "flags": flags}


def _spot_excursion_for_target(target_pts: float, delta: float, gamma: float) -> float:
    """Favorable spot excursion Y* needed for the premium to gain target_pts:
    solve d*Y + 0.5*g*Y^2 = T for Y >= 0."""
    d = abs(delta)
    if gamma < 1e-6:
        return target_pts / d if d > 0 else math.inf
    return (-d + math.sqrt(d * d + 2.0 * gamma * target_pts)) / gamma


def _touch_probability(y_star: float, mu: float, sigma: float) -> float:
    """P(favorable excursion reaches y_star within the minute), reflection
    approximation on Y ~ N(mu, sigma)."""
    if not math.isfinite(y_star) or sigma <= 0:
        return 0.0
    return min(1.0, 2.0 * (1.0 - _phi((y_star - mu) / sigma)))


def score_candidate(
    *,
    delta: float,
    gamma: float,
    vega_per_pct: float,
    theta_per_day: float,
    premium_open_est: float,
    spread_pts: float | None,
    oi_score: float | None,
    vol_score: float | None,
    iv_pct: float | None,
    atm_iv_pct: float | None,
    mu_fav: float,
    sigma: float,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Score one candidate leg. Returns expected favorable/adverse premium
    moves (points), model-estimate hit probabilities, and the two independent
    ranking scores.

    Historical-adjustment hook: once >= observationSessions of outcomes exist,
    a per-strike multiplier derived from realized-vs-predicted performance can
    be applied here (params["historical"] block). Deliberately NO code path in
    v1 — the observation window collects the data that would justify it.
    """
    flags: list[str] = ["DIV_MODELED_ZERO"]  # dIV=0 in v1; vega kept for audit
    d = abs(delta)
    g = max(0.0, gamma)
    theta_1m = theta_per_day / 375.0  # premium decay over one session minute

    if d < 0.05:
        flags.append("DELTA_TOO_SMALL")

    # Favorable / adverse spot excursions (driftless-BM expected-max heuristic).
    k = float(params["mfeExpectFactor"])
    e_mfe_spot = mu_fav + k * sigma
    e_mae_spot = max(0.0, -mu_fav + k * sigma)

    # Premium response: gamma adds on the favorable side, cushions the adverse
    # side (long option). Theta bleeds both.
    exp_mfe = max(0.0, d * e_mfe_spot + 0.5 * g * e_mfe_spot ** 2 + theta_1m)
    exp_mae = max(0.0, d * e_mae_spot - 0.5 * g * e_mae_spot ** 2) + abs(theta_1m)

    p10 = _touch_probability(_spot_excursion_for_target(10.0, d, g), mu_fav, sigma)
    p15 = _touch_probability(_spot_excursion_for_target(15.0, d, g), mu_fav, sigma)
    if d < 0.05:
        p10 = min(p10, 0.01)
        p15 = min(p15, 0.01)

    # RANK 1 — MAX MOVEMENT: raw expected favorable move, no liquidity terms.
    score_max = exp_mfe

    # RANK 2 — RISK-ADJUSTED.
    lf = 0.5
    if oi_score is not None:
        lf += 0.25 * max(0.0, min(1.0, oi_score))
    else:
        flags.append("OI_UNAVAILABLE")
    if vol_score is not None:
        lf += 0.25 * max(0.0, min(1.0, vol_score))
    else:
        flags.append("VOLUME_UNAVAILABLE")

    iv_pen = 1.0
    if iv_pct is not None and atm_iv_pct:
        if iv_pct > atm_iv_pct * float(params["relIvPenaltyThreshold"]):
            iv_pen = float(params["relIvPenalty"])
            flags.append("REL_IV_PENALIZED")

    if spread_pts is None or spread_pts <= 0:
        spread_pts = max(
            float(params["defaultSpreadFracOfPremium"]) * max(0.0, premium_open_est),
            float(params["defaultSpreadFloorPts"]),
        )
        flags.append("SPREAD_ESTIMATED")

    score_risk = lf * iv_pen * score_max / (exp_mae + spread_pts + 0.01)

    viable = p10 >= float(params["pViableFloor"])
    if not viable:
        flags.append("NOT_VIABLE")

    return {
        "expMfePts": round(exp_mfe, 2),
        "expMaePts": round(exp_mae, 2),
        "p10": round(p10, 4),
        "p15": round(p15, 4),
        "scoreMax": round(score_max, 4),
        "scoreRisk": round(score_risk, 4),
        "spreadPts": round(spread_pts, 2),
        "viable": viable,
        "flags": flags,
    }


def rank_candidates(scored: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    """Two INDEPENDENT rankings over viable candidates. Mutates each dict with
    rankMax/rankRisk (1-based). Returns (max_move_winner, risk_adj_winner)
    labels, or (None, None) when nothing is viable."""
    viable = [c for c in scored if c.get("viable")]
    by_max = sorted(viable, key=lambda c: c["scoreMax"], reverse=True)
    by_risk = sorted(viable, key=lambda c: c["scoreRisk"], reverse=True)
    for i, c in enumerate(by_max):
        c["rankMax"] = i + 1
    for i, c in enumerate(by_risk):
        c["rankRisk"] = i + 1
    for c in scored:
        c.setdefault("rankMax", None)
        c.setdefault("rankRisk", None)
    return (
        by_max[0]["label"] if by_max else None,
        by_risk[0]["label"] if by_risk else None,
    )


def no_trade_reason(
    direction: str | None,
    confidence: float | None,
    availability: dict[str, bool],
    params: dict[str, Any],
) -> str | None:
    """First failing NO TRADE guard, or None when tradeable. Checked in order.
    `availability` keys: strikes, spotRef, optionBaseline.

    NOTE: the absence of LIVE pre-open Greeks/IV is explicitly NOT a NO TRADE
    condition. Fyers documents that IV, Greeks and OI-change may not refresh
    while the market is closed, so a pre-open chain read is expected to be
    unavailable or stale. The option-sensitivity baseline legitimately comes
    from the PREVIOUS session; only the total absence of any previous-session
    option data (`optionBaseline`) blocks a prediction.
    """
    if direction is None:
        return "NO_DIRECTION"
    if direction in ("FLAT", "NO_TRADE"):
        return "DIRECTION_FLAT"
    if confidence is None or confidence < float(params["confMin"]):
        return "LOW_CONFIDENCE"
    if not availability.get("strikes"):
        return "NO_STRIKES"
    if not availability.get("spotRef"):
        return "NO_SPOT_REFERENCE"
    if not availability.get("optionBaseline"):
        return "NO_OPTION_BASELINE"
    return None


def compute_outcomes(
    series: list[tuple[float, float]],
    horizons: tuple[int, ...] = (60, 180, 300),
) -> list[dict[str, Any]]:
    """Per-horizon actuals from a per-second premium series.

    series: [(seconds_since_091500, ltp)] sorted ascending; favorable = premium
    UP (long option, both CE and PE). Returns one dict per horizon:
    {horizonS, openPremium, premiumAt, movePts, mfePts, maePts, hit10, hit15,
     tt10S, tt15S, samples}. Empty series -> []."""
    if not series:
        return []
    series = sorted(series)
    open_premium = series[0][1]
    out: list[dict[str, Any]] = []
    for h in horizons:
        window = [(t, p) for t, p in series if t <= h]
        if not window:
            continue
        moves = [(t, p - open_premium) for t, p in window]
        mfe = max(m for _, m in moves)
        mae = min(m for _, m in moves)
        tt10 = next((t for t, m in moves if m >= 10.0), None)
        tt15 = next((t for t, m in moves if m >= 15.0), None)
        last_t, last_p = window[-1]
        out.append({
            "horizonS": h,
            "openPremium": round(open_premium, 2),
            "premiumAt": round(last_p, 2),
            "movePts": round(last_p - open_premium, 2),
            "mfePts": round(mfe, 2),
            "maePts": round(mae, 2),
            "hit10": tt10 is not None,
            "hit15": tt15 is not None,
            "tt10S": tt10,
            "tt15S": tt15,
            "samples": len(window),
        })
    return out
