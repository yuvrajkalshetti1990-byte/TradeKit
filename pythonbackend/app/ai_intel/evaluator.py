"""Stage E — Evaluation (PR-6 / M1): scores predictions vs reality — design §4.0.

Runs FIRST in the post-close job (before Phase 0's context-pack build) so
tomorrow's pack embeds today's just-computed self-performance (design §4.1
point 6). No LLM — pure arithmetic, fully testable. No trade-links yet —
design explicitly scopes FOLLOWED/DIVERGED/UNRELATED classification to PR-13
("no trade-links yet").

What this evaluator does NOT score (deliberately, not an oversight):
`strategy_viable` is always None here. Judging whether a `strategy_rec`
(e.g. "short-straddle", "directional CE") was viable requires the actual
strategy-posture taxonomy, which PR-7's rules engine has not defined yet.
Inventing a heuristic against an undefined vocabulary now would risk being
wrong once PR-7 fixes it — the column exists and stays legitimately None
until a later PR can score it correctly (mirrors CLAUDE.md's "mark held/
future, do not invent behavior" principle for a Pine input with no consumer).

Same pure/orchestration split as PR-4/PR-5: `score_prediction()` is pure
(candle bars + one prediction row in, an outcome dict out — fixture-testable,
"5 synthetic days" AC); `evaluate_predictions_for_date()` is the async DB/
fetch orchestration the scheduler (PR-6) calls.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

FLAT_TOLERANCE_PCT = 0.02  # small dead-zone around zero, matching the style
                           # regime_engine's SIDEWAYS classification uses


def _direction_from_move(move_pct: float) -> str:
    if move_pct > FLAT_TOLERANCE_PCT:
        return "UP"
    if move_pct < -FLAT_TOLERANCE_PCT:
        return "DOWN"
    return "FLAT"


def score_prediction(
    prediction: dict[str, Any],
    index_day_bar: dict[str, Any],
    index_open_ref_bar: dict[str, Any] | None,
    strike_premium_bars: dict[float, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """PURE. `index_day_bar` = {"open","high","low","close"} for the full
    trading day. `index_open_ref_bar` = a reference bar near the end of the
    "opening window" (e.g. ~09:45) or None if unavailable — direction_hit
    then degrades to scoring against the day direction instead (documented
    in `notes`), never silently guessing. `strike_premium_bars` = {strike:
    {"day_open","day_close"}} for the prediction's recommended strikes, or
    None/empty if unavailable (that section of the outcome is simply
    omitted, not fabricated)."""
    day_open = index_day_bar["open"]
    day_high, day_low, day_close = index_day_bar["high"], index_day_bar["low"], index_day_bar["close"]

    actual_day_move_pct = (day_close - day_open) / day_open * 100
    actual_day_direction = _direction_from_move(actual_day_move_pct)

    actual_open_direction = None
    actual_open_move_pct = None
    if index_open_ref_bar is not None:
        ref_price = index_open_ref_bar["close"]
        actual_open_move_pct = (ref_price - day_open) / day_open * 100
        actual_open_direction = _direction_from_move(actual_open_move_pct)

    # Phase 1/2 predict "opening_direction" (design §4.2) — score against the
    # open-window truth when available; degrade to day direction otherwise.
    scored_actual = actual_open_direction if actual_open_direction is not None else actual_day_direction

    predicted_direction = prediction.get("direction")
    direction_hit: int | None = None
    if predicted_direction in ("UP", "DOWN", "FLAT"):
        direction_hit = 1 if predicted_direction == scored_actual else 0
    # NO_TRADE made no directional call — never right or wrong.

    if predicted_direction == "UP":
        max_favorable_pct = (day_high - day_open) / day_open * 100
        max_adverse_pct = (day_low - day_open) / day_open * 100
    elif predicted_direction == "DOWN":
        max_favorable_pct = (day_open - day_low) / day_open * 100
        max_adverse_pct = (day_open - day_high) / day_open * 100
    else:  # FLAT / NO_TRADE — no directional bias to orient MFE/MAE against
        max_favorable_pct = (day_high - day_open) / day_open * 100
        max_adverse_pct = (day_low - day_open) / day_open * 100

    confidence = prediction.get("confidence_calibrated")
    brier = (confidence - direction_hit) ** 2 if (
        confidence is not None and direction_hit is not None
    ) else None

    strike_outcomes: list[dict[str, Any]] | None = None
    if strike_premium_bars:
        strike_outcomes = []
        for strike, bars in strike_premium_bars.items():
            o, c = bars.get("day_open"), bars.get("day_close")
            if o is None or c is None or o == 0:
                continue
            move_pct = (c - o) / o * 100
            strike_outcomes.append({
                "strike": strike,
                "premiumMoveDirection": _direction_from_move(move_pct),
                "premiumMovePct": move_pct,
            })

    notes: list[str] = []
    if index_open_ref_bar is None:
        notes.append("open_ref_unavailable; direction_hit scored vs actual_day_direction")

    return {
        "actual_open_direction": actual_open_direction,
        "actual_open_move_pct": actual_open_move_pct,
        "actual_day_direction": actual_day_direction,
        "actual_day_move_pct": actual_day_move_pct,
        "direction_hit": direction_hit,
        "strategy_viable": None,  # deferred — see module docstring
        "max_favorable_pct": max_favorable_pct,
        "max_adverse_pct": max_adverse_pct,
        "strike_premium_outcome_json": strike_outcomes,
        "brier": brier,
        "notes": "; ".join(notes) or None,
    }


# ── strikes_json parsing (defensive — PR-7 hasn't fixed the shape yet) ──────

def _extract_strikes(strikes_json_raw: Any) -> list[float]:
    """Best-effort extraction of a flat strike-number list from whatever
    shape `ai_predictions.strikes_json` holds. PR-7 (not yet built) owns the
    real schema — this must not crash on an unexpected shape; it degrades to
    an empty list, which simply means strike-premium scoring is skipped for
    that prediction, not that scoring fails."""
    if strikes_json_raw is None:
        return []
    data = strikes_json_raw
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return []
    if isinstance(data, list):
        out = []
        for item in data:
            if isinstance(item, (int, float)):
                out.append(float(item))
            elif isinstance(item, dict):
                v = item.get("strike") or item.get("strikePrice")
                if v is not None:
                    out.append(float(v))
        return out
    if isinstance(data, dict):
        for key in ("top", "strikes", "candidates"):
            if key in data:
                return _extract_strikes(data[key])
    return []


# ── Index-level day bars (fetched — the underlying is never in `candles`) ──

async def _fetch_index_day_bars(
    index_name: str, trading_date: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(day_bar, open_ref_bar~09:45) for the underlying index itself. Never
    stored in the `candles` table (the runner only ever writes CE/PE/
    straddle option symbols) — this is exactly the design §4.0 phrase
    'fyers_model.fetch_symbol_history for the index'. NIFTY-only through M4
    (execution-plan assumption #4) — the Fyers index symbol for other
    indices is not a verified string in this codebase and is not guessed."""
    if index_name != "NIFTY":
        logger.warning(
            "AI_STAGE_E_INDEX_NOT_SUPPORTED | index=%s — NIFTY-only through M4", index_name,
        )
        return None, None

    from app.models.fyers_model import fetch_symbol_history
    try:
        bars = await fetch_symbol_history(
            "NSE:NIFTY50-INDEX", resolution="1",
            range_from=trading_date, range_to=trading_date,
        )
    except Exception as exc:
        logger.warning("AI_STAGE_E_INDEX_FETCH_FAILED | date=%s | error=%s", trading_date, exc)
        return None, None
    if not bars:
        return None, None

    day_bar = {
        "open": bars[0]["open"],
        "high": max(b["high"] for b in bars),
        "low": min(b["low"] for b in bars),
        "close": bars[-1]["close"],
    }
    ref_bar = _last_bar_at_or_before(bars, target_hour=9, target_minute=45)
    return day_bar, ref_bar


def _last_bar_at_or_before(
    bars: list[dict[str, Any]], target_hour: int, target_minute: int,
) -> dict[str, Any] | None:
    candidates: list[tuple[datetime, dict[str, Any]]] = []
    for b in bars:
        try:
            dt = datetime.fromisoformat(b["date"])
        except Exception:
            continue
        if (dt.hour, dt.minute) <= (target_hour, target_minute):
            candidates.append((dt, b))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[-1][1]


async def _fetch_strike_premium_bars(
    index_name: str, trading_date: str, prediction: dict[str, Any],
) -> dict[float, dict[str, Any]] | None:
    """Reads the EXISTING `candles` table for each recommended strike's
    STRADDLE symbol (the same `STRADDLE:{INDEX}:{STRIKE}` convention
    `data_engine.fetch_strike_candles` already writes — not invented here).
    A strike with no stored candles for the date is simply omitted."""
    strikes = _extract_strikes(prediction.get("strikes_json"))
    if not strikes:
        return None

    from db.ai_models import get_stored_candles_for_symbol_date

    out: dict[float, dict[str, Any]] = {}
    for strike in strikes:
        symbol = f"STRADDLE:{index_name}:{int(strike)}"
        try:
            bars = await get_stored_candles_for_symbol_date(symbol, trading_date)
        except Exception as exc:
            logger.warning(
                "AI_STAGE_E_STRIKE_CANDLES_FAILED | symbol=%s | error=%s", symbol, exc,
            )
            continue
        if bars:
            out[strike] = {"day_open": bars[0]["open"], "day_close": bars[-1]["close"]}
    return out or None


# ── Trade-link classification (PR-13 / M4) — design §4.0 point 4 ───────────
#
# design's exact rule: "classify each as FOLLOWED / DIVERGED / UNRELATED
# relative to the day's recommendation (matching on direction + strike ± 1
# step + entry within recommended window)."
#
# Interpretation note (documented, not silently decided — CLAUDE.md "do not
# invent behavior"): `ai_predictions.direction` is UP/DOWN/FLAT/NO_TRADE
# (market direction), while `trades.direction` is the strategy's SHORT/LONG
# *side* (which config section entered it) — the two are not the same
# vocabulary and are not directly comparable. The genuinely comparable
# "directional" signal both an AI recommendation and an executed trade carry
# is the OPTION LEG: `strategy_rec` ("directional CE"/"directional PE"/
# "short-straddle"/"stay-out", from strategy_matrix.py — already part of
# design §2.2's reuse table) vs. the trade's `option_type` (CE/PE). This
# function matches on that leg instead of the raw direction string.

_EXPECTED_LEGS_BY_POSTURE: dict[str, frozenset[str]] = {
    "directional CE": frozenset({"CE"}),
    "directional PE": frozenset({"PE"}),
    "short-straddle": frozenset({"CE", "PE"}),
}


def _expected_option_legs(strategy_rec: str | None) -> frozenset[str] | None:
    """None means no actionable recommendation to compare a trade against
    (stay-out / unrecognized posture) — every such trade is UNRELATED."""
    return _EXPECTED_LEGS_BY_POSTURE.get(strategy_rec or "")


def _parse_entry_window(entry_window: str | None) -> tuple[str, str] | None:
    """Extracts the leading 'HH:MM-HH:MM' prefix from strings like
    '09:15-09:25, or after first 3-min close confirms direction'. None for
    'NONE' or any unparseable/absent value — degrades open (see
    classify_trade_link), never rejects on this alone."""
    if not entry_window:
        return None
    m = re.match(r"^(\d{2}:\d{2})-(\d{2}:\d{2})", entry_window.strip())
    return (m.group(1), m.group(2)) if m else None


def _extract_entry_hhmm(entry_time: str | None) -> str | None:
    if not entry_time:
        return None
    m = re.search(r"(\d{2}):(\d{2})", entry_time[10:])
    return f"{m.group(1)}:{m.group(2)}" if m else None


def classify_trade_link(
    prediction: dict[str, Any],
    trade_option_type: str | None,
    trade_strike: float | None,
    trade_entry_time: str | None,
    strike_step: float,
) -> tuple[str, str]:
    """PURE. Returns (relation, reason). See module-level note above for the
    'direction' interpretation. A trade FOLLOWS when its leg matches the
    recommended posture's expected leg(s), its strike is within one ladder
    step of a recommended strike, AND (when parseable) its entry falls
    inside the recommended window. Anything else, given an actionable
    recommendation, is DIVERGED. No actionable recommendation at all is
    UNRELATED — there was nothing to follow or diverge from."""
    expected_legs = _expected_option_legs(prediction.get("strategy_rec"))
    if expected_legs is None:
        return "UNRELATED", "NO_ACTIONABLE_RECOMMENDATION"

    recommended_strikes = _extract_strikes(prediction.get("strikes_json"))
    leg_match = bool(trade_option_type) and trade_option_type in expected_legs
    strike_match = bool(
        trade_strike is not None and recommended_strikes
        and any(abs(trade_strike - s) <= strike_step for s in recommended_strikes)
    )

    window = _parse_entry_window(prediction.get("entry_window"))
    time_match = True  # unparseable window / missing entry time degrades OPEN, not a rejection
    if window is not None:
        entry_hhmm = _extract_entry_hhmm(trade_entry_time)
        if entry_hhmm is not None:
            time_match = window[0] <= entry_hhmm <= window[1]

    if leg_match and strike_match and time_match:
        return "FOLLOWED", "MATCHES_RECOMMENDATION"
    return "DIVERGED", "DOES_NOT_MATCH_RECOMMENDATION"


def _final_prediction_of_day(predictions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """'The day's recommendation' (design's singular phrasing) — the most
    refined standing view of the day: the latest Phase-2 row if any Phase 2
    ran, else the latest Phase-1 row. Includes SUPERSEDED/EVALUATED rows
    (only FAILED/CREATED are excluded — a FAILED row was never published as
    advice; CREATED never got past its own rules-persist step)."""
    usable = [p for p in predictions if p.get("status") not in ("FAILED", "CREATED")]
    phase2 = [p for p in usable if p.get("phase") == 2]
    pool = phase2 if phase2 else [p for p in usable if p.get("phase") == 1]
    if not pool:
        return None
    return max(pool, key=lambda p: p["id"])


async def link_trades_for_date(index_name: str, trading_date: str) -> list[dict[str, Any]]:
    """Join `trades` + `manual_trades` for the date/index, classify each vs
    the day's final recommendation, and persist `ai_trade_links` rows.
    Returns the persisted link dicts (test/report convenience)."""
    from db.ai_models import get_predictions_for_date, insert_trade_link
    from db.models import load_trade_history
    from db.manual_models import list_manual_trades
    from app.ai_intel.window import strike_step_for_index

    predictions = await get_predictions_for_date(trading_date, index_name)
    final_prediction = _final_prediction_of_day(predictions)
    strike_step = strike_step_for_index(index_name)

    strategy_trades = await load_trade_history(date=trading_date)
    strategy_trades = [t for t in strategy_trades if t.get("index_name") == index_name]

    _active, closed_manual = await list_manual_trades(index_name)
    manual_trades = [t for t in closed_manual if str(t.get("entryTime") or t.get("entry_time") or "")[:10] == trading_date]

    links: list[dict[str, Any]] = []
    for trade in strategy_trades:
        if final_prediction is None:
            relation, reason = "UNRELATED", "NO_PREDICTION_FOR_DATE"
        else:
            relation, reason = classify_trade_link(
                final_prediction, trade.get("option_type"), trade.get("strike_price"),
                trade.get("entry_time"), strike_step,
            )
        link = {
            "prediction_id": final_prediction["id"] if final_prediction else None,
            "trade_id": trade.get("trade_id"), "trade_source": "STRATEGY",
            "relation": relation, "trade_pnl": trade.get("realized_pnl"),
            "counterfactual_note": reason,
        }
        if link["prediction_id"] is not None:
            await insert_trade_link(link)
        links.append(link)

    for trade in manual_trades:
        option_type = trade.get("optionType") or trade.get("option_type")
        strike_price = trade.get("strike") or trade.get("strike_price")
        entry_time = trade.get("entryTime") or trade.get("entry_time")
        if final_prediction is None:
            relation, reason = "UNRELATED", "NO_PREDICTION_FOR_DATE"
        else:
            relation, reason = classify_trade_link(
                final_prediction, option_type, strike_price, entry_time, strike_step,
            )
        link = {
            "prediction_id": final_prediction["id"] if final_prediction else None,
            "trade_id": trade.get("manualTradeId") or trade.get("manual_trade_id"),
            "trade_source": "MANUAL", "relation": relation,
            "trade_pnl": trade.get("realizedPnl") or trade.get("realized_pnl"),
            "counterfactual_note": reason, "user_override": True,
        }
        if link["prediction_id"] is not None:
            await insert_trade_link(link)
        links.append(link)

    return links


# ── Lead/lag statistics (design §4.6) ───────────────────────────────────────

CONFIDENCE_DECAY_THRESHOLD = 0.2  # one calibration band — matches schemas.py's own


def compute_lead_lag_stats(
    timeline_rows: list[dict[str, Any]], actual_day_direction: str | None,
) -> dict[str, Any]:
    """'Did confidence decay LEAD adverse moves (good) or LAG them (bad)?'
    (design §4.6/§4.0). Provisional, documented metric (mirrors this
    codebase's other 'hand-set, not fitted' precedents): finds the first
    timeline mark where calibrated confidence for the STANDING direction
    dropped by >= one calibration band from its running peak, and reports
    how far before/after the trading day ended that decay occurred. Returns
    `{"decayDetected": bool, "decayTimestamp": str|None, "minutesBeforeClose": float|None}`
    — `minutesBeforeClose` is None when no decay was ever observed (a
    stubbornly-held call, or too few rows to judge)."""
    directional_rows = [
        r for r in timeline_rows
        if r.get("direction") in ("UP", "DOWN") and r.get("confidence_calibrated") is not None
    ]
    if len(directional_rows) < 2:
        return {"decayDetected": False, "decayTimestamp": None, "minutesBeforeClose": None}

    peak = directional_rows[0]["confidence_calibrated"]
    for row in directional_rows[1:]:
        conf = row["confidence_calibrated"]
        if peak - conf >= CONFIDENCE_DECAY_THRESHOLD:
            close_ts = directional_rows[-1].get("ts")
            minutes_before_close = None
            try:
                t_decay = datetime.fromisoformat(row["ts"])
                t_close = datetime.fromisoformat(close_ts)
                minutes_before_close = (t_close - t_decay).total_seconds() / 60.0
            except Exception:
                pass
            return {
                "decayDetected": True, "decayTimestamp": row.get("ts"),
                "minutesBeforeClose": minutes_before_close,
            }
        peak = max(peak, conf)

    return {"decayDetected": False, "decayTimestamp": None, "minutesBeforeClose": None}


# ── Window adoption-gate report (design §4.5) ───────────────────────────────

ADOPTION_GATE_MIN_SESSIONS = 60
ADOPTION_GATE_COVERAGE_RATIO = 0.95  # design: "captures >= 95% of what the static window captures"


async def compute_window_adoption_gate_report(index_name: str) -> dict[str, Any]:
    """design §4.5's exact gate: 'the adaptive rule becomes the default only
    after >= 60 sessions in which it (a) captures >= 95% of what the static
    window captures ... while averaging fewer strikes, or (b) demonstrably
    avoids coverage misses the static window suffered.' Reads the trailing
    packs' `window.static.coverage` / `window.adaptiveCoverage` fields
    (context_builder.py, PR-13 addition — see its own docstring) directly;
    packs built before that addition simply lack `adaptiveCoverage` and are
    excluded from the comparison (empty-safe cold-start, same pattern as
    every other self-performance aggregate in this package)."""
    from db.ai_models import get_recent_context_packs

    packs = await get_recent_context_packs(index_name, limit=ADOPTION_GATE_MIN_SESSIONS)
    comparable: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for pack_row in packs:
        try:
            payload = json.loads(pack_row["payload_json"])
        except Exception:
            continue
        window = payload.get("window") or {}
        static_coverage = window.get("coverage")
        adaptive_coverage = window.get("adaptiveCoverage")
        if static_coverage and adaptive_coverage:
            comparable.append((static_coverage, adaptive_coverage))

    n = len(comparable)
    if n < ADOPTION_GATE_MIN_SESSIONS:
        return {
            "eligible": False, "sessionsAvailable": n, "sessionsRequired": ADOPTION_GATE_MIN_SESSIONS,
            "reason": "INSUFFICIENT_SESSIONS", "criterionA": None, "criterionB": None,
        }

    oi_ratios = [
        (a["pctOiCaptured"] / s["pctOiCaptured"])
        for s, a in comparable
        if s.get("pctOiCaptured") and a.get("pctOiCaptured") is not None
    ]
    avg_ratio = (sum(oi_ratios) / len(oi_ratios)) if oi_ratios else None
    avg_static_strikes = sum(s["strikeCount"] for s, _ in comparable) / n
    avg_adaptive_strikes = sum(a["strikeCount"] for _, a in comparable) / n
    criterion_a = bool(
        avg_ratio is not None and avg_ratio >= ADOPTION_GATE_COVERAGE_RATIO
        and avg_adaptive_strikes < avg_static_strikes
    )

    static_misses = sum(1 for s, _ in comparable if s.get("dayRangeInsideWindow") is False)
    adaptive_misses = sum(1 for _, a in comparable if a.get("dayRangeInsideWindow") is False)
    criterion_b = bool(static_misses > 0 and adaptive_misses < static_misses)

    return {
        "eligible": criterion_a or criterion_b,
        "sessionsAvailable": n, "sessionsRequired": ADOPTION_GATE_MIN_SESSIONS,
        "reason": None,
        "criterionA": {
            "met": criterion_a, "avgCoverageRatio": avg_ratio,
            "avgStaticStrikes": avg_static_strikes, "avgAdaptiveStrikes": avg_adaptive_strikes,
        },
        "criterionB": {
            "met": criterion_b, "staticRangeMisses": static_misses, "adaptiveRangeMisses": adaptive_misses,
        },
    }


# ── Rolling segmented hit rates (design §4.0 point 5: "7/30/90-day hit rates") ─

async def compute_segmented_hit_rates(index_name: str, now: datetime | None = None) -> dict[str, Any]:
    """7/30/90-CALENDAR-day hit rates (not row-count windows — multiple
    predictions/day would otherwise skew a row-limit toward recent days
    disproportionately). Feeds the scoreboard (PR-13)."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from db.ai_models import get_recent_evaluated_outcomes

    ist = ZoneInfo("Asia/Kolkata")
    now = now or datetime.now(ist)
    outcomes = await get_recent_evaluated_outcomes(index_name, limit=1000)

    result: dict[str, Any] = {}
    for days in (7, 30, 90):
        cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d")
        window = [
            o for o in outcomes
            if o.get("trading_date", "") >= cutoff and o.get("direction_hit") is not None
        ]
        hits = [o["direction_hit"] for o in window]
        result[f"{days}d"] = {
            "n": len(hits), "hitRate": (sum(hits) / len(hits)) if hits else None,
        }
    return result


# ── Async orchestration ──────────────────────────────────────────────────────

async def evaluate_predictions_for_date(index_name: str, trading_date: str) -> dict[str, Any]:
    """Score every unscored prediction for one (index, date). Idempotent by
    construction: already-EVALUATED rows have status='EVALUATED', which the
    READY/SUPERSEDED filter below excludes on any re-run. SUPERSEDED rows
    ARE scored (design §6.5 — 'otherwise supersession becomes a way to hide
    misses')."""
    from db.ai_models import get_predictions_for_date, save_prediction_outcome, transition_prediction

    all_predictions = await get_predictions_for_date(trading_date, index_name)
    to_score = [p for p in all_predictions if p["status"] in ("READY", "SUPERSEDED")]
    if not to_score:
        return {"scored": 0, "total_candidates": 0, "skipped_reason": "no_unscored_predictions", "errors": []}

    index_day_bar, index_open_ref_bar = await _fetch_index_day_bars(index_name, trading_date)
    if index_day_bar is None:
        logger.warning("AI_STAGE_E_NO_INDEX_DATA | index=%s | date=%s", index_name, trading_date)
        return {"scored": 0, "total_candidates": len(to_score), "skipped_reason": "no_index_data", "errors": []}

    scored = 0
    errors: list[dict[str, Any]] = []
    for prediction in to_score:
        try:
            strike_bars = await _fetch_strike_premium_bars(index_name, trading_date, prediction)
            outcome = score_prediction(prediction, index_day_bar, index_open_ref_bar, strike_bars)
            outcome["prediction_id"] = prediction["id"]
            await save_prediction_outcome(outcome)
            await transition_prediction(prediction["id"], "EVALUATED", reason="STAGE_E")
            scored += 1
        except Exception as exc:
            logger.warning(
                "AI_STAGE_E_SCORE_FAILED | prediction_id=%s | error=%s", prediction.get("id"), exc,
            )
            errors.append({"prediction_id": prediction.get("id"), "error": str(exc)})

    trade_links_linked = 0
    if scored > 0:
        # Gated on scored > 0 (not merely "ran"): ai_trade_links has no
        # unique constraint on (prediction_id, trade_id), so re-running this
        # against an already-fully-scored day (to_score would be empty,
        # scored=0, this block skipped) would otherwise duplicate every
        # trade's link row. This still allows a rare double-count if a NEW
        # prediction is manually created after Stage E already ran once
        # today — a documented, accepted edge case, not a designed dedup.
        try:
            links = await link_trades_for_date(index_name, trading_date)
            trade_links_linked = len(links)
        except Exception as exc:
            logger.warning("AI_STAGE_E_TRADE_LINK_FAILED | index=%s | date=%s | error=%s", index_name, trading_date, exc)

    return {
        "scored": scored, "total_candidates": len(to_score), "skipped_reason": None,
        "errors": errors, "trade_links_linked": trade_links_linked,
    }
