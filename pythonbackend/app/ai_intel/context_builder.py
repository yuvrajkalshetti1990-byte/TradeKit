"""Context Pack builder (PR-5 / M1): Phase 0's artifact — design §4.1, §6.2.

Two layers, deliberately separated (mirrors the PR-4 pure/orchestration
split):

  - `build_context_pack()` is PURE: given every input already fetched, it
    computes every feature (chain/price/regime/window/IV-rank/self-perf/
    TradeKit-perf), assembles the payload, checksums it, and returns a dict
    shaped exactly like an `ai_context_packs` row. Fully fixture-testable,
    zero network (PR-4/PR-5's AC).
  - `fetch_and_build_context_pack()` is the async orchestration shell: it
    performs the REAL fetches (Fyers chain, NSE chain fallback, Fyers candle
    history, India VIX quote) and DB reads (prior pack, IV history, daily P&L,
    Stage E outcomes), then calls the pure builder and persists the result.
    This is what the 15:45 post-close scheduler job (PR-6) calls. Every fetch
    step degrades gracefully (None/empty + a logged reason) rather than
    raising — "missing chain at build time -> status=PARTIAL pack, never a
    crash" (execution plan §3, PR-5 risk).

Daily-bar acquisition note: this codebase has no established Fyers daily-
resolution convention (every existing caller uses `resolution="1"` or the
index's own intraday timeframe) — inventing an unverified resolution string
here would be exactly the kind of undocumented behavior CLAUDE.md prohibits.
Daily OHLC is instead derived by rolling up the SAME intraday history this
codebase already fetches reliably (`aggregate_daily_bars`, a new, non-Pine-
overlapping aggregation — nothing existing produces daily bars from 1-min
history, so there is nothing to conflict with).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from app.ai_intel.features import chain_features as cf
from app.ai_intel.features import price_features as pf
from app.ai_intel.features import regime_features as rf
from app.ai_intel import window as win
# NOTE: align_and_build_straddle / build_fyers_symbol are no longer imported.
# They were needed only to roll the ATM option's intraday history into a daily
# straddle series; the daily series now comes from the underlying index, so
# this module no longer reaches into data_engine at all. (aggregate_daily_bars
# below is retained — it is still exercised directly and by its own tests.)

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "pack@1"
PACK_SIZE_WARN_BYTES = 20_000  # design targets ~15 KB; warn (never fail) past this
IV_RANK_MIN_SESSIONS = 60      # design §4.1 point 3: cold-start threshold
IV_RANK_TRAILING_SESSIONS = 252
VIX_PERCENTILE_TRAILING_SESSIONS = 60  # design §4.5: "60-day 80th percentile"
DEFAULT_PROFILE_PRICE_STEP = 5.0

# Fyers strikes-per-side for the pack's chain snapshot. Verified live: 50 ->
# 101 unique strikes, which is a genuine full chain for Max Pain (design §4.5).
FULL_CHAIN_STRIKECOUNT = 50

# Daily-bar acquisition. `resolution="D"` was previously called "an unverified
# resolution string" and avoided; it is now VERIFIED against the live Fyers API
# (2026-07-27: NSE:NIFTY50-INDEX, 90-day range -> 62 daily OHLCV bars), so the
# roll-up-from-intraday workaround is no longer needed for the index series.
DAILY_RESOLUTION = "D"
# 90 calendar days ~= 62 sessions: comfortably covers ATR(14) + 20 gap records
# with slack for holidays, without pulling a year of bars on every build.
DAILY_HISTORY_LOOKBACK_DAYS = 90

# Underlying-index history symbols. Kept explicit rather than derived: a wrong
# guess here silently produces a plausible-but-wrong daily series. Only symbols
# actually verified against the API belong here — NIFTY is verified; the others
# stay absent (the caller degrades honestly and logs) until confirmed, matching
# evaluator.py's existing NIFTY-only stance for index scoring.
INDEX_HISTORY_SYMBOLS: dict[str, str] = {
    "NIFTY": "NSE:NIFTY50-INDEX",
}


def index_history_symbol(index_name: str) -> str | None:
    return INDEX_HISTORY_SYMBOLS.get((index_name or "").upper())


def _normalize_daily_bars(raw_bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fyers history rows -> the {date,open,high,low,close,volume} shape the
    price/regime feature functions expect, with `date` as a plain YYYY-MM-DD.

    Fyers returns an ISO timestamp (e.g. '2026-07-27T05:30:00+05:30'); the
    feature layer compares `date` against `trading_date` strings, so the time
    component must be dropped or every comparison silently fails."""
    out: list[dict[str, Any]] = []
    for b in raw_bars:
        day = str(b.get("date", ""))[:10]
        if not day:
            continue
        out.append({
            "date": day, "open": b.get("open"), "high": b.get("high"),
            "low": b.get("low"), "close": b.get("close"), "volume": b.get("volume", 0) or 0,
        })
    return out


# ── Daily-bar aggregation (new, non-Pine-overlapping) ───────────────────────

def aggregate_daily_bars(intraday_candles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Roll up ordered intraday candles (any sub-daily timeframe, each with an
    ISO `date` timestamp) into one OHLCV bar per calendar day, oldest first.
    Not a reimplementation of anything — the runner has no daily-bar concept
    at all; it operates entirely on its own 3-min grid."""
    by_day: dict[str, list[dict[str, Any]]] = {}
    for c in intraday_candles:
        day = str(c.get("date", ""))[:10]
        if not day:
            continue
        by_day.setdefault(day, []).append(c)

    bars: list[dict[str, Any]] = []
    for day in sorted(by_day):
        day_candles = by_day[day]
        bars.append({
            "date": day,
            "open": day_candles[0]["open"],
            "high": max(c["high"] for c in day_candles),
            "low": min(c["low"] for c in day_candles),
            "close": day_candles[-1]["close"],
            "volume": sum(c.get("volume", 0) or 0 for c in day_candles),
        })
    return bars


# ── IV Rank + VIX percentile (design §4.1 point 3, §4.5) ────────────────────

def compute_iv_rank(
    today_atm_iv: float | None,
    iv_history: list[dict[str, Any]],
    vix_percentile_60d: float | None,
    min_sessions: int = IV_RANK_MIN_SESSIONS,
) -> dict[str, Any]:
    """Percentile of today's ATM IV within the trailing stored history.
    Cold-start (< min_sessions rows, or today's IV unavailable): substitute
    the VIX percentile and tag `source: "VIX_PROXY"` (design §4.1 point 3)."""
    valid = [h["atm_iv"] for h in iv_history if h.get("atm_iv") is not None]
    valid = valid[:IV_RANK_TRAILING_SESSIONS]
    if today_atm_iv is not None and len(valid) >= min_sessions:
        rank = sum(1 for v in valid if v <= today_atm_iv) / len(valid) * 100
        return {"value": rank, "source": "HISTORY", "sessionsUsed": len(valid)}
    return {"value": vix_percentile_60d, "source": "VIX_PROXY", "sessionsUsed": len(valid)}


def compute_vix_percentile_60d(
    today_vix: float | None, iv_history: list[dict[str, Any]],
) -> float | None:
    """Rank of today's India VIX within its OWN trailing 60-session history —
    a DIFFERENT question from IV Rank (that's option IV; this is the raw
    index). Feeds window widening (design §4.5), not the pack's ivRank field.
    Reuses the SAME ai_iv_history rows (vix_close column) — one table serves
    both purposes, no separate storage needed."""
    if today_vix is None:
        return None
    history = [h["vix_close"] for h in iv_history if h.get("vix_close") is not None]
    history = history[:VIX_PERCENTILE_TRAILING_SESSIONS]
    if not history:
        return None
    return sum(1 for v in history if v <= today_vix) / len(history) * 100


# ── Self-performance + TradeKit-performance (empty-safe) ────────────────────

def compute_self_performance(outcomes: list[dict[str, Any]], max_misses: int = 3) -> dict[str, Any]:
    """Rolling accuracy aggregates from Stage E outcomes (design §4.1 point 6).
    Empty-safe: Stage E (PR-6) hasn't run yet in a fresh deployment, so this
    is ALWAYS the {} case today — that is the expected, not degraded, state."""
    hits = [o["direction_hit"] for o in outcomes if o.get("direction_hit") is not None]
    briers = [o["brier"] for o in outcomes if o.get("brier") is not None]
    misses = [o for o in outcomes if o.get("direction_hit") == 0][:max_misses]
    return {
        "n": len(outcomes),
        "hitRate": (sum(hits) / len(hits)) if hits else None,
        "brierAvg": (sum(briers) / len(briers)) if briers else None,
        "recentMisses": [
            {"tradingDate": m.get("trading_date"), "phase": m.get("phase"),
             "direction": m.get("direction"), "actual": m.get("actual_day_direction")}
            for m in misses
        ],
    }


def compute_tradekit_performance(daily_pnl_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Daily P&L aggregates from the EXISTING `daily_pnl` table (design §4.1
    point 7). Empty-safe for the same reason as self-performance: a fresh
    deployment or a new index has no trading history yet."""
    if not daily_pnl_rows:
        return {"daysTraded": 0, "totalRealizedPnl": None, "totalTrades": 0,
                "winDays": 0, "avgDailyPnl": None}
    total_pnl = sum(r["realized_pnl"] for r in daily_pnl_rows)
    total_trades = sum((r.get("short_trades") or 0) + (r.get("long_trades") or 0) for r in daily_pnl_rows)
    win_days = sum(1 for r in daily_pnl_rows if r["realized_pnl"] > 0)
    days = len(daily_pnl_rows)
    return {
        "daysTraded": days, "totalRealizedPnl": total_pnl,
        "totalTrades": total_trades, "winDays": win_days,
        "avgDailyPnl": total_pnl / days,
    }


# ── Pack assembly ────────────────────────────────────────────────────────────

@dataclass
class ContextBuildInputs:
    trading_date: str
    index_name: str
    revision: int
    spot_price: float
    atm_strike: float
    strike_step: float
    days_to_expiry: int
    is_expiry_day: bool
    chain: list[dict[str, Any]]                        # FULL chain, merged+normalized
    previous_day_oi_by_strike: dict[float, dict[str, float]] | None
    atm_straddle_price: float | None
    today_vix: float | None
    iv_history: list[dict[str, Any]]                    # from get_iv_history(), newest-first
    daily_ohlc: list[dict[str, Any]]                    # oldest-first, LAST row = today
    prev_day_intraday_candles: list[dict[str, Any]]
    straddle_candles_for_regime: list[dict[str, Any]]   # daily-timeframe, design §4.1 point 5
    combined_ltp: float
    combined_open: float
    ce_gain: float
    pe_gain: float
    selected_strikes: list[float]
    self_performance_outcomes: list[dict[str, Any]] = field(default_factory=list)
    daily_pnl_rows: list[dict[str, Any]] = field(default_factory=list)
    profile_price_step: float = DEFAULT_PROFILE_PRICE_STEP


def _canonical_checksum(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_context_pack(inputs: ContextBuildInputs) -> dict[str, Any]:
    """PURE: assemble the full Context Pack. Never raises on missing data —
    every section degrades independently and `status` reflects the worst
    degradation (FULL / PARTIAL / MISSING)."""
    t0 = time.monotonic()
    missing: list[str] = []

    # -- chain features --
    if inputs.chain:
        strike_oi = cf.compute_strike_oi(inputs.chain, inputs.previous_day_oi_by_strike)
        pcr = cf.compute_pcr(inputs.chain)
        max_pain_strike = cf.compute_max_pain(inputs.chain)
        atm_iv_result = cf.compute_atm_iv(
            inputs.chain, inputs.spot_price, inputs.atm_strike, inputs.days_to_expiry,
        )
        atm_delta = None
        if atm_iv_result.atm_iv is not None:
            atm_delta = cf.compute_strike_delta(
                inputs.spot_price, inputs.atm_strike, atm_iv_result.atm_iv,
                inputs.days_to_expiry, "CE",
            )
    else:
        missing.append("chain")
        strike_oi, pcr = [], cf.PcrResult(None, None, 0, 0)
        max_pain_strike, atm_iv_result, atm_delta = None, cf.AtmIvResult(None, None, None), None

    # -- IV rank / VIX percentile (needs chain's ATM IV + iv_history) --
    vix_percentile = compute_vix_percentile_60d(inputs.today_vix, inputs.iv_history)
    iv_rank = compute_iv_rank(
        atm_iv_result.atm_iv if inputs.chain else None, inputs.iv_history, vix_percentile,
    )

    # -- price features --
    prev_day_ctx = pf.compute_prev_day_price_context(inputs.prev_day_intraday_candles)
    if prev_day_ctx is None:
        missing.append("prevDayPrice")
    gap_history = pf.compute_gap_history(inputs.daily_ohlc)
    volume_profile = pf.compute_volume_profile(
        inputs.prev_day_intraday_candles, inputs.profile_price_step,
    )
    atr_context = pf.compute_atr_context(inputs.daily_ohlc)
    if atr_context is None:
        missing.append("atrContext")  # expected during the first ~14 days of history

    # -- regime features (daily-timeframe, per design §4.1 point 5) --
    regime = rf.compute_regime_features(
        inputs.straddle_candles_for_regime, inputs.combined_ltp,
        inputs.combined_open, inputs.ce_gain, inputs.pe_gain,
    )
    if regime is None:
        missing.append("regime")

    # -- windows --
    static_window = win.compute_static_window(
        inputs.atm_strike, inputs.strike_step, vix_percentile, inputs.is_expiry_day,
        max_pain_strike, inputs.selected_strikes,
    )
    adaptive_window = win.compute_adaptive_window(
        inputs.atm_strike, inputs.strike_step, inputs.atm_straddle_price,
    )
    oi_delta_by_strike = {
        s.strike: abs(s.ce_oi_chg_vs_prev_pack or s.ce_oi_chg_reported or 0)
                  + abs(s.pe_oi_chg_vs_prev_pack or s.pe_oi_chg_reported or 0)
        for s in strike_oi
    }
    volume_by_strike = {
        row["strike"]: (row["ce"].get("volume") or 0) + (row["pe"].get("volume") or 0)
        for row in inputs.chain
    }
    today_bar = inputs.daily_ohlc[-1] if inputs.daily_ohlc else None
    realized_low = today_bar["low"] if today_bar and today_bar.get("date") == inputs.trading_date else None
    realized_high = today_bar["high"] if today_bar and today_bar.get("date") == inputs.trading_date else None
    coverage = win.compute_window_coverage(
        static_window, oi_delta_by_strike, volume_by_strike,
        realized_low, realized_high, inputs.selected_strikes,
    )
    # PR-13 addition: design §4.5 says the shadow computation "logs both
    # windows plus daily coverage metrics into the pack" — the original PR-4/
    # PR-5 implementation only ever computed coverage for the STATIC window,
    # leaving the adaptive-window comparison design §4.5's own >=60-session
    # adoption gate needs uncomputed. This completes that already-approved
    # requirement (additive field, no existing field changes shape) rather
    # than inventing new scope — evaluator.py's PR-13 adoption-gate report is
    # the first real consumer.
    adaptive_coverage = win.compute_window_coverage(
        adaptive_window, oi_delta_by_strike, volume_by_strike,
        realized_low, realized_high, inputs.selected_strikes,
    )

    # -- self / TradeKit performance (empty-safe by construction) --
    self_perf = compute_self_performance(inputs.self_performance_outcomes)
    tradekit_perf = compute_tradekit_performance(inputs.daily_pnl_rows)

    payload: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "tradingDate": inputs.trading_date,
        "indexName": inputs.index_name,
        "revision": inputs.revision,
        "chain": {
            "atmStrike": inputs.atm_strike,
            "spotPrice": inputs.spot_price,
            "daysToExpiry": inputs.days_to_expiry,
            "strikeOi": [s.to_dict() for s in strike_oi],
            "pcr": pcr.to_dict(),
            "maxPainStrike": max_pain_strike,
            "atmIv": atm_iv_result.to_dict(),
            "atmDelta": atm_delta,
            "ivRank": iv_rank,
            # PR-9 addition: the raw ATM CE+PE combined LTP this pack was
            # built with. Was already computed here (fed into the shadow
            # adaptive-EM window below) but never persisted, so a later
            # consumer (Phase 1's strike_rules "expected move" input) had no
            # way to read it back without re-deriving it from the window's
            # already-clamped half-width — purely additive, no existing
            # field changes shape.
            "atmStraddlePrice": inputs.atm_straddle_price,
        },
        "price": {
            "prevDay": prev_day_ctx.__dict__ if prev_day_ctx else None,
            "gapHistory": [g.to_dict() for g in gap_history],
            "volumeProfile": volume_profile.to_dict() if volume_profile else None,
            "atrContext": atr_context.to_dict() if atr_context else None,
        },
        "regime": regime.to_dict() if regime else None,
        "window": {
            "static": static_window.to_dict(),
            "adaptiveEm": adaptive_window.to_dict(),
            "coverage": coverage.to_dict(),
            "adaptiveCoverage": adaptive_coverage.to_dict(),
        },
        "selfPerformance": self_perf,
        "tradeKitPerformance": tradekit_perf,
        "dataQuality": {"missingComponents": missing},
    }

    checksum = _canonical_checksum(payload)
    size_bytes = len(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    if size_bytes > PACK_SIZE_WARN_BYTES:
        logger.warning(
            "AI_PACK_SIZE_BUDGET | index=%s date=%s bytes=%d > warn_budget=%d",
            inputs.index_name, inputs.trading_date, size_bytes, PACK_SIZE_WARN_BYTES,
        )

    if "chain" in missing:
        status = "MISSING"
    elif missing:
        status = "PARTIAL"
    else:
        status = "FULL"

    return {
        "trading_date": inputs.trading_date,
        "index_name": inputs.index_name,
        "revision": inputs.revision,
        "schema_version": SCHEMA_VERSION,
        "atm_strike": inputs.atm_strike,
        "window_lo": static_window.window_lo,
        "window_hi": static_window.window_hi,
        "window_rule": static_window.rule,
        "payload_json": payload,
        "iv_rank_source": iv_rank["source"],
        "checksum": checksum,
        "build_ms": int((time.monotonic() - t0) * 1000),
        "status": status,
    }


# ── Async orchestration shell (real I/O; every step degrades, never raises) ─

async def _safe_call(label: str, coro):
    try:
        return await coro
    except Exception as exc:
        logger.warning("AI_CONTEXT_BUILD_FETCH_FAILED | step=%s | error=%s", label, exc)
        return None


async def fetch_and_build_context_pack(
    index_name: str,
    trading_date: str,
    spot_price: float,
    atm_strike: float,
    days_to_expiry: int,
    is_expiry_day: bool,
    expiry_yy: int,
    expiry_mm: int,
    expiry_dd: int,
    selected_strikes: list[float],
    combined_ltp: float,
    combined_open: float,
    ce_gain: float,
    pe_gain: float,
    revision: int = 1,
) -> dict[str, Any]:
    """Phase 0 orchestration (design §4.1): fetch everything, build the pack,
    persist it + the day's IV-history row. Called by the 15:45 post-close job
    (PR-6). Every fetch degrades independently — the pack always builds,
    possibly PARTIAL/MISSING, never a crash."""
    from app.models.fyers_model import fetch_fyers_option_chain, fetch_symbol_history
    from app.models.market_model import fetch_nifty_chain, fetch_market_index_data
    from db.ai_models import get_iv_history, get_latest_context_pack, get_daily_pnl_history, get_recent_evaluated_outcomes

    strike_step = win.strike_step_for_index(index_name)

    # Broker-primary chain. FULL_CHAIN_STRIKECOUNT (not the wrapper's default 5)
    # because Max Pain is a full-chain argmin by definition (design §4.5) — a
    # 5-strike window would silently mis-locate the minimum.
    fyers_raw = await _safe_call(
        "fyers_chain", _to_thread_call(fetch_fyers_option_chain, spot_price, FULL_CHAIN_STRIKECOUNT),
    )
    fyers_rows = cf.normalize_fyers_chain(fyers_raw)
    # NSE is now a FALLBACK, and is only attempted when the broker chain came
    # back unusable. It is blocked outright from datacenter IPs (production
    # returns an HTML block page), so calling it unconditionally just spent a
    # 10s timeout on every pack build for nothing.
    nse_rows: list[dict[str, Any]] = []
    if not fyers_rows:
        logger.warning("AI_CHAIN_BROKER_EMPTY_TRYING_NSE_FALLBACK | index=%s", index_name)
        nse_raw = await _safe_call("nse_chain", fetch_nifty_chain())
        nse_rows = cf.normalize_nse_chain(nse_raw)
    chain = cf.merge_chain_sources(fyers_rows, nse_rows)
    logger.info(
        "AI_CHAIN_SOURCED | index=%s | strikes=%d | broker_rows=%d | nse_fallback_rows=%d",
        index_name, len(chain), len(fyers_rows), len(nse_rows),
    )

    prev_pack = await _safe_call(
        "prev_pack", get_latest_context_pack(_previous_trading_date(trading_date), index_name),
    )
    previous_day_oi_by_strike = None
    if prev_pack and prev_pack.get("payload_json"):
        try:
            prev_payload = json.loads(prev_pack["payload_json"])
            previous_day_oi_by_strike = {
                row["strike"]: {"ceOi": row["ceOi"], "peOi": row["peOi"]}
                for row in prev_payload.get("chain", {}).get("strikeOi", [])
            }
        except Exception as exc:
            logger.warning("AI_CONTEXT_BUILD_PREV_PACK_PARSE_FAILED | error=%s", exc)

    # ── Daily series: the UNDERLYING INDEX, not the ATM straddle ─────────────
    #
    # Corrected 2026-07-27. These bars feed prevDay OHLC, gap history, daily
    # ATR, the volume profile and the daily indicator regime. They were built
    # from the ATM straddle's own premium history, which is the wrong
    # instrument for all five:
    #
    #  1. Theta contaminates it. Straddle premium decays toward expiry
    #     regardless of direction, so "daily ATR" measured decay + vol rather
    #     than the index's actual range.
    #  2. It is structurally impossible. A weekly contract has existed for
    #     days, so a 15-bar ATR / 14-bar regime can never be satisfied, and the
    #     series breaks across expiries. Observed in production: exactly ONE
    #     daily bar, so atrContext/regime/prevDayPrice were permanently None
    #     and the direction score lost its regime component every single day.
    #  3. A "gap" on an option premium is a decay artifact; on the index it is
    #     a real, tradeable overnight gap — which is what gap history means.
    #  4. Decisive: the prediction is GRADED against the index. Stage E's
    #     `_fetch_index_day_bars` scores actual_day_direction from
    #     NSE:NIFTY50-INDEX open->close, and `direction` is UP/DOWN/FLAT of the
    #     index. Features must describe the instrument the call is scored on.
    #
    # Deliberately NOT changed: the CE-vs-PE "price regime" below still comes
    # from option legs. That signal is same-day (needs no multi-day history)
    # and is genuinely option-derived — CE outperforming PE is real directional
    # pressure. Only the multi-day/indicator series moves to the index.
    #
    # This does NOT touch Pine parity: parity governs the live 3-min straddle
    # engine (strategy_runner/incremental_engine), which is untouched here.
    index_symbol = index_history_symbol(index_name)
    daily_ohlc: list[dict[str, Any]] = []
    prev_day_intraday: list[dict[str, Any]] = []
    if index_symbol:
        today = date.fromisoformat(trading_date)
        daily_raw = await _safe_call("index_daily_history", fetch_symbol_history(
            index_symbol, resolution=DAILY_RESOLUTION,
            range_from=(today - timedelta(days=DAILY_HISTORY_LOOKBACK_DAYS)).isoformat(),
            range_to=today.isoformat(),
        )) or []
        daily_ohlc = _normalize_daily_bars(daily_raw)
        # Volume profile wants one session's INTRADAY bars; fetch the previous
        # session's 1-min index bars only (cheap, one extra call).
        if len(daily_ohlc) >= 2:
            prev_day_str = daily_ohlc[-2]["date"]
            prev_day_intraday = await _safe_call("index_prev_day_intraday", fetch_symbol_history(
                index_symbol, resolution="1", range_from=prev_day_str, range_to=prev_day_str,
            )) or []
    else:
        logger.warning(
            "AI_PACK_NO_INDEX_SYMBOL | index=%s — daily price/regime features unavailable",
            index_name,
        )
    straddle_candles_for_regime = daily_ohlc  # design §4.1 point 5: "daily series"
    logger.info(
        "AI_PACK_DAILY_SERIES | index=%s | symbol=%s | daily_bars=%d | prev_day_intraday=%d",
        index_name, index_symbol, len(daily_ohlc), len(prev_day_intraday),
    )

    vix_row = await _safe_call("vix_quote", fetch_market_index_data("INDIA VIX"))
    today_vix = None
    if vix_row:
        today_vix = vix_row.get("lastPrice") or vix_row.get("last") or vix_row.get("ltp")

    iv_history = await _safe_call("iv_history", get_iv_history(index_name)) or []
    daily_pnl_rows = await _safe_call("daily_pnl", get_daily_pnl_history(index_name)) or []
    self_perf_outcomes = await _safe_call(
        "self_perf_outcomes", get_recent_evaluated_outcomes(index_name, before_date=trading_date),
    ) or []

    atm_straddle_price = None
    atm_row = next((r for r in chain if r["strike"] == atm_strike), None)
    if atm_row and atm_row["ce"].get("ltp") is not None and atm_row["pe"].get("ltp") is not None:
        atm_straddle_price = atm_row["ce"]["ltp"] + atm_row["pe"]["ltp"]

    inputs = ContextBuildInputs(
        trading_date=trading_date, index_name=index_name, revision=revision,
        spot_price=spot_price, atm_strike=atm_strike, strike_step=strike_step,
        days_to_expiry=days_to_expiry, is_expiry_day=is_expiry_day,
        chain=chain, previous_day_oi_by_strike=previous_day_oi_by_strike,
        atm_straddle_price=atm_straddle_price, today_vix=today_vix,
        iv_history=iv_history, daily_ohlc=daily_ohlc,
        prev_day_intraday_candles=prev_day_intraday,
        straddle_candles_for_regime=straddle_candles_for_regime,
        combined_ltp=combined_ltp, combined_open=combined_open,
        ce_gain=ce_gain, pe_gain=pe_gain, selected_strikes=selected_strikes,
        self_performance_outcomes=self_perf_outcomes, daily_pnl_rows=daily_pnl_rows,
    )
    pack_row = build_context_pack(inputs)

    from db.ai_models import save_context_pack, append_iv_history
    pack_row["id"] = await save_context_pack(pack_row)
    if pack_row["payload_json"]["chain"]["atmIv"]["atmIv"] is not None or today_vix is not None:
        await append_iv_history({
            "trading_date": trading_date, "index_name": index_name,
            "atm_iv": pack_row["payload_json"]["chain"]["atmIv"]["atmIv"],
            "vix_close": today_vix,
        })
    return pack_row


async def reanchor_pack_to_master_atm(
    pack_payload: dict[str, Any],
    index_name: str,
    trading_date: str,
    new_atm: float,
    selected_strikes: list[float],
    new_revision: int,
) -> dict[str, Any] | None:
    """Surgically re-anchor a stored pack's ATM-specific fields to `new_atm`
    (today's Strike Selection Master S3 — the strike we will actually trade),
    persist it as `new_revision`, and return the ai_context_packs ROW shape
    (with payload_json as a dict, matching fetch_and_build_context_pack).

    Only the strike-dependent fields move: `chain.atmStrike / atmIv / atmDelta /
    atmStraddlePrice` and the static + adaptive windows. The candle-derived
    sections (price, regime, self/tradeKit performance) and the full-chain
    features (pcr, maxPain, strikeOi) are preserved verbatim — none depend on the
    ATM anchor, so a full pre-open rebuild (which would blank the candle-derived
    regime) is deliberately avoided.

    Two deliberate preservations:
      - `ivRank` is kept as-is: it is a percentile of ATM IV within the 60-day IV
        history, and a few-point ATM shift moves ATM IV by cents — its percentile
        is effectively unchanged, and recomputing would need extra VIX/IV-history
        fetches for no material difference.
      - the static window's VIX-widening decision (encoded in its half-width /
        reason) is carried across the shift, so widening is never silently lost.

    Fresh chain fetch: at the pre-open re-anchor time (~09:10) options are not yet
    trading, so this returns prev-close-based data — the same data quality the
    15:45 post-close build used. NIFTY-only (the AI runs NIFTY-only, and the
    shared option-chain helper is NIFTY-scoped).

    Fail-open: returns None on any failure; the caller keeps the original pack."""
    import copy
    from dataclasses import replace
    from db.ai_models import save_context_pack

    try:
        pack = copy.deepcopy(pack_payload)
        chain_section = pack.get("chain") or {}
        old_atm = chain_section.get("atmStrike")
        spot_price = chain_section.get("spotPrice")
        days_to_expiry = chain_section.get("daysToExpiry")
        max_pain = chain_section.get("maxPainStrike")
        strike_step = win.strike_step_for_index(index_name)
        is_expiry_day = bool((days_to_expiry or 0) == 0)

        from app.models.fyers_model import fetch_fyers_option_chain
        from app.models.market_model import fetch_nifty_chain

        fyers_raw = await _safe_call(
            "reanchor_fyers_chain",
            _to_thread_call(fetch_fyers_option_chain, spot_price, FULL_CHAIN_STRIKECOUNT),
        )
        fyers_rows = cf.normalize_fyers_chain(fyers_raw)
        nse_rows: list[dict[str, Any]] = []
        if not fyers_rows:
            nse_rows = cf.normalize_nse_chain(await _safe_call("reanchor_nse_chain", fetch_nifty_chain()))
        chain = cf.merge_chain_sources(fyers_rows, nse_rows)

        atm_iv_result = cf.AtmIvResult(None, None, None)
        atm_delta = None
        atm_straddle_price = None
        if chain and spot_price is not None and days_to_expiry is not None:
            atm_iv_result = cf.compute_atm_iv(chain, spot_price, new_atm, days_to_expiry)
            if atm_iv_result.atm_iv is not None:
                atm_delta = cf.compute_strike_delta(
                    spot_price, new_atm, atm_iv_result.atm_iv, days_to_expiry, "CE",
                )
            atm_row = next((r for r in chain if r["strike"] == new_atm), None)
            if atm_row and atm_row["ce"].get("ltp") is not None and atm_row["pe"].get("ltp") is not None:
                atm_straddle_price = atm_row["ce"]["ltp"] + atm_row["pe"]["ltp"]

        static_window = win.compute_static_window(
            new_atm, strike_step, None, is_expiry_day, max_pain, selected_strikes,
        )
        # Preserve the ORIGINAL VIX-widening decision (half-width + reason) — a
        # re-anchor must never silently narrow a widened window.
        old_static = (pack.get("window") or {}).get("static") or {}
        old_half = old_static.get("halfWidthStrikes")
        if old_half is not None and old_half != static_window.half_width_strikes:
            static_window = replace(
                static_window,
                half_width_strikes=old_half,
                window_lo=new_atm - old_half * strike_step,
                window_hi=new_atm + old_half * strike_step,
                reason=old_static.get("reason"),
            )
        adaptive_window = win.compute_adaptive_window(new_atm, strike_step, atm_straddle_price)

        chain_section["atmStrike"] = new_atm
        chain_section["atmIv"] = atm_iv_result.to_dict()
        chain_section["atmDelta"] = atm_delta
        chain_section["atmStraddlePrice"] = atm_straddle_price
        pack["chain"] = chain_section
        window_section = pack.get("window") or {}
        window_section["static"] = static_window.to_dict()
        window_section["adaptiveEm"] = adaptive_window.to_dict()
        pack["window"] = window_section
        pack["revision"] = new_revision

        missing = (pack.get("dataQuality") or {}).get("missingComponents") or []
        status = "MISSING" if "chain" in missing else ("PARTIAL" if missing else "FULL")

        row = {
            "trading_date": trading_date, "index_name": index_name,
            "revision": new_revision,
            "schema_version": pack.get("schemaVersion", SCHEMA_VERSION),
            "atm_strike": new_atm,
            "window_lo": static_window.window_lo, "window_hi": static_window.window_hi,
            "window_rule": static_window.rule,
            "payload_json": pack,
            "iv_rank_source": (chain_section.get("ivRank") or {}).get("source"),
            "checksum": _canonical_checksum(pack), "build_ms": 0, "status": status,
        }
        row["id"] = await save_context_pack(row)
        logger.info(
            "AI_PACK_REANCHORED | index=%s | date=%s | old_atm=%s | new_atm=%s | revision=%s",
            index_name, trading_date, old_atm, new_atm, new_revision,
        )
        return row
    except Exception as exc:
        logger.warning(
            "AI_PACK_REANCHOR_FAILED | index=%s | date=%s | %s: %s",
            index_name, trading_date, type(exc).__name__, exc,
        )
        return None


# ── Lazy pack resolution: the pack is a CACHE, not a hard dependency ────────
#
# Design correction (post-deploy, 2026-07-27): every phase previously treated
# a missing Context Pack as terminal (`SKIPPED_NO_PACK`), which made the
# 15:45 post-close job a single point of failure — if it never ran (first
# deploy, an outage, a restart across the window), the NEXT morning produced
# no intelligence at all even though every underlying input was still
# available. That is what happened on the first production session.
#
# A Context Pack is a PERFORMANCE OPTIMISATION ("Phase 1 needs zero heavy
# work because Phase 0 already did it", design §9) — it is not the source of
# truth. Everything in it is derivable on demand from the same inputs Phase 0
# would have used. So a missing pack is now REBUILT from the previous trading
# day's source data, persisted, and the phase continues. A phase skips only
# when the underlying source data itself is genuinely unavailable.
#
# The rebuild deliberately reproduces what the missed post-close job WOULD
# have produced (source = the previous trading day's close), rather than
# improvising a different pack from mid-session data — so a rebuilt pack and
# a scheduled pack are the same artifact, and downstream reasoning does not
# have to care which path produced it.

PACK_REBUILD_MAX_LOOKBACK_SESSIONS = 5
PACK_REBUILD_TIMEOUT_SEC = 90.0  # design §13-M1 budget: "pack builds < 60 s NIFTY"

JOB_PACK_LAZY_REBUILD = "PACK_LAZY_REBUILD"


@dataclass(frozen=True)
class PackResolution:
    """Outcome of resolving a Context Pack for a (date, index)."""
    pack: dict[str, Any] | None   # ai_context_packs ROW shape (payload_json is TEXT)
    source: str                   # "EXISTING" | "REBUILT" | "UNAVAILABLE"
    reason: str | None            # source date used, or why it is unavailable


async def ensure_context_pack(
    index_name: str,
    trading_date: str,
    timeout: float | None = PACK_REBUILD_TIMEOUT_SEC,
    max_lookback_sessions: int = PACK_REBUILD_MAX_LOOKBACK_SESSIONS,
) -> PackResolution:
    """Return the pack for (trading_date, index), rebuilding it if missing.

    Fast path (pack already stored) performs NO work and is never blocked by
    `timeout` — a zero/negative budget only suppresses a *rebuild*.

    Rebuild walks back up to `max_lookback_sessions` trading days looking for
    a source day with usable Phase-0 inputs (a Strike Selection Master row is
    the hard requirement). The first usable source day wins; the freshest
    possible source is therefore always preferred.

    Never raises: every failure resolves to PackResolution(pack=None, ...)
    with a machine-readable reason, matching every other AI job's contract.
    """
    from db.ai_models import get_latest_context_pack, write_run_log

    existing = await get_latest_context_pack(trading_date, index_name)
    if existing is not None:
        return PackResolution(existing, "EXISTING", None)

    if timeout is not None and timeout <= 0:
        logger.warning(
            "AI_PACK_REBUILD_NO_BUDGET | index=%s | date=%s", index_name, trading_date,
        )
        return PackResolution(None, "UNAVAILABLE", "NO_TIME_BUDGET_FOR_REBUILD")

    # Function-local import: scheduler owns Phase-0 input gathering and the
    # trading-calendar helpers, and imports THIS module for the build. The
    # cycle is real but resolved at call time, matching the existing
    # phases.py -> scheduler._derive_today_gains precedent. Deliberately not
    # "fixed" by moving those helpers: test_ai_scheduler.py monkeypatches
    # `scheduler._is_market_day`, so relocating it would silently break the
    # calendar mocking those tests depend on.
    from app.ai_intel.scheduler import (
        _Phase0InputsUnavailable, _gather_phase0_inputs, _previous_trading_date,
    )

    t0 = time.monotonic()
    source_date = trading_date
    failures: list[str] = []

    for _ in range(max_lookback_sessions):
        source_date = _previous_trading_date(index_name, source_date)
        try:
            inputs = await _gather_phase0_inputs(index_name, source_date, trading_date)
        except _Phase0InputsUnavailable as exc:
            failures.append(f"{source_date}:{exc}")
            continue
        except Exception as exc:  # a genuinely unexpected gather failure
            failures.append(f"{source_date}:UNEXPECTED:{exc}")
            continue

        logger.info(
            "AI_PACK_REBUILD_STARTED | index=%s | target=%s | source=%s",
            index_name, trading_date, source_date,
        )
        try:
            build = fetch_and_build_context_pack(revision=1, **inputs)
            if timeout is not None:
                await asyncio.wait_for(build, timeout=timeout)
            else:
                await build
        except asyncio.TimeoutError:
            logger.warning(
                "AI_PACK_REBUILD_TIMEOUT | index=%s | target=%s | budget=%.1fs",
                index_name, trading_date, timeout,
            )
            await _log_rebuild(write_run_log, trading_date, index_name, "TIMEOUT",
                               f"source={source_date}", t0)
            return PackResolution(None, "UNAVAILABLE", "REBUILD_TIMEOUT")
        except Exception as exc:
            logger.warning(
                "AI_PACK_REBUILD_FAILED | index=%s | target=%s | source=%s | error=%s",
                index_name, trading_date, source_date, exc,
            )
            await _log_rebuild(write_run_log, trading_date, index_name, "ERROR",
                               f"source={source_date}: {exc}", t0)
            return PackResolution(None, "UNAVAILABLE", f"REBUILD_FAILED:{exc}")

        # Re-read through the DAO so the returned shape is byte-identical to
        # the fast path (payload_json as stored TEXT, not the builder's dict).
        rebuilt = await get_latest_context_pack(trading_date, index_name)
        if rebuilt is None:  # defensive: build claimed success but nothing persisted
            await _log_rebuild(write_run_log, trading_date, index_name, "ERROR",
                               "BUILD_SUCCEEDED_BUT_PACK_NOT_FOUND", t0)
            return PackResolution(None, "UNAVAILABLE", "REBUILD_NOT_PERSISTED")

        logger.info(
            "AI_PACK_REBUILT | index=%s | target=%s | source=%s | status=%s",
            index_name, trading_date, source_date, rebuilt.get("status"),
        )
        await _log_rebuild(write_run_log, trading_date, index_name,
                           rebuilt.get("status") or "REBUILT", f"source={source_date}", t0)
        return PackResolution(rebuilt, "REBUILT", f"REBUILT_FROM:{source_date}")

    reason = "NO_SOURCE_DATA_IN_LOOKBACK:" + "; ".join(failures) if failures else "NO_SOURCE_DATA"
    logger.warning(
        "AI_PACK_REBUILD_NO_SOURCE | index=%s | target=%s | looked_back=%d | detail=%s",
        index_name, trading_date, max_lookback_sessions, reason,
    )
    await _log_rebuild(write_run_log, trading_date, index_name, "SKIPPED_NO_SOURCE_DATA", reason, t0)
    return PackResolution(None, "UNAVAILABLE", reason)


async def _log_rebuild(write_run_log, trading_date, index_name, status, error, t0) -> None:
    """Audit every rebuild attempt in ai_run_log — the operator must be able
    to see that a pack was reconstructed (and from which source day) rather
    than silently appearing."""
    try:
        await write_run_log({
            "run_date": trading_date, "job": JOB_PACK_LAZY_REBUILD,
            "index_name": index_name, "status": status, "error": error,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        })
    except Exception as exc:  # audit must never break the caller
        logger.warning("AI_PACK_REBUILD_LOG_FAILED | error=%s", exc)


async def _to_thread_call(fn, *args, **kwargs):
    """fetch_fyers_option_chain is synchronous (network-blocking) — run it off
    the event loop like the rest of this codebase does for sync SDK calls."""
    import asyncio
    return await asyncio.to_thread(fn, *args, **kwargs)


def _previous_trading_date(trading_date: str) -> str:
    """Calendar previous day (holiday/weekend-aware lookup is Stage E/scheduler's
    job via market_session; here we only need a best-effort key to look up
    yesterday's pack for ΔOI — if no pack exists at that key, ΔOI degrades to
    None, which is the documented cold-start behavior, not an error)."""
    from datetime import datetime, timedelta
    d = datetime.strptime(trading_date, "%Y-%m-%d")
    return (d - timedelta(days=1)).strftime("%Y-%m-%d")
