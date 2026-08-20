"""Opening Move Strike — orchestration (all I/O). Advisory-only.

Predicts, before 09:13 IST, which S1–S5 leg (CE if AI direction UP, PE if
DOWN) is most likely to make +10..+15 premium points in the first minute after
the 09:15 open, then captures per-second actuals for ALL 10 candidate legs
(counterfactual learning) at 1m/3m/5m horizons.

INFORMATION BOUNDARY (the design rule this module exists to respect)
-------------------------------------------------------------------
The prediction is frozen at 09:13 and may consume only two things:

  1. TODAY's pre-market NIFTY state — pre-open value, previous close, gap,
     expected move, support, resistance, invalidation, AI direction/confidence.
  2. The PREVIOUS session's option-chain data for S1-S5 CE/PE — LTP, IV, the
     Greeks, OI, OI change, volume, bid/ask where available, intrinsic and
     extrinsic value, distance from spot/ATM and moneyness.

The previous-session option data is the SENSITIVITY BASELINE; today's
pre-market NIFTY state supplies the move to push through it. Today's live
option data after 09:15 is validation-only and must never reach the
prediction.

Fyers documents that IV, Greeks and OI-change may NOT refresh while the market
is closed, so pre-open Greeks/IV are treated as unavailable by default. Their
absence is explicitly NOT a NO_TRADE condition — the baseline legitimately
comes from the previous session. `greeks=1` is kept as an OPTIONAL live path
behind `params["useLiveChainGreeks"]`, gated on empirical freshness evidence
that this module records every session.

Every consumed input is stamped with its source and as-of instant in an
`InformationSet` ledger, persisted with the prediction, so the 09:13 boundary
is auditable after the fact rather than merely asserted.

Hard boundaries:
  - READS the existing AI Phase-1 prediction and Strike Selection Master —
    never modifies either.
  - No order placement, no broker mutation — quotes/chain/history GETs only.
  - Never raises out of its public functions; every failure becomes an honest
    status/flag. Missing data is marked unavailable, never invented.
  - NIFTY-only v1 (chain endpoint + master are NIFTY-scoped). Extension point:
    _INDEX_SYMBOL.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.services import opening_move_model as omm
from db.opening_move_models import (
    get_outcomes,
    get_prediction,
    upsert_outcomes,
    upsert_prediction,
)

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
_INDEX_SYMBOL = {"NIFTY": "NSE:NIFTY50-INDEX"}

MARKET_OPEN_HMS = (9, 15, 0)
SAMPLER_END_SECONDS = 305  # 5m horizon + 5s slack
# 2s, not 1s. The live tick path is WS-driven (strategy_runner._ltp_cache is fed
# by the websocket), so this REST polling does not contend with it for the tick
# feed. It does still share the Fyers REST quotes endpoint with other REST
# callers during 09:15–09:20 — the window MarketOpenEntryService depends on for
# session-tick validity (§13.5/§13.6) — and an advisory subsystem must never
# risk throttling anything the P0 path touches (§1 priority ladder). 2s still
# yields ~30 samples inside the primary 60s horizon.
SAMPLER_INTERVAL_SEC = 2.0
# Armed more than this many seconds after 09:15:00 → refuse to sample.
LATE_ARM_TOLERANCE_SEC = 2.0

# The Fyers SDK passes no timeout to `requests`, so a stalled connection hangs
# the calling thread FOREVER. Off-loading to a thread keeps the event loop
# responsive but does not bound the await — without these budgets a single hung
# call would block the scheduler tick, and with it the 09:13 deadline, the
# sampler arming and the candle fallback, for the rest of the session.
QUOTES_TIMEOUT_SEC = 8.0
CHAIN_TIMEOUT_SEC = 10.0
SAMPLER_QUOTES_TIMEOUT_SEC = 3.0

# Serializes the scheduled run against a manual POST /run. Both call
# run_prediction and upsert the SAME (trading_date, index) row; overlapping
# runs would double the broker calls and let the loser's payload win.
_predict_lock = asyncio.Lock()


async def _call_broker(fn, *args, timeout: float, label: str, default):
    """Run a blocking Fyers SDK call off the event loop with a hard timeout.

    Follows the codebase's documented off-loading pattern
    (context_builder._to_thread_call) and adds the deadline budget that
    phases.py already applies to its own pre-09:13 work. On timeout or error
    returns `default`, so the documented degraded path (computed Greeks,
    unavailable-marked fields) owns the outcome instead of a hang.

    ponytail: a timed-out call's thread keeps running to completion in the
    default executor — Python cannot cancel it. Bounded in practice (a handful
    of calls per session, 32-worker default pool); revisit only if the pool is
    ever shared with something high-volume.
    """
    try:
        return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("OPENING_MOVE_BROKER_TIMEOUT | call=%s | budget=%.1fs", label, timeout)
        return default
    except Exception:
        logger.exception("OPENING_MOVE_BROKER_ERROR | call=%s", label)
        return default


def _now_ist() -> datetime:
    return datetime.now(IST)


def _quotes_map(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """One fetch_quotes call → {symbol: raw v-dict}. Empty on any failure."""
    from app.models.fyers_model import fetch_quotes
    try:
        resp = fetch_quotes(symbols, use_cache=False)
        if not resp or resp.get("s") != "ok":
            return {}
        return {
            item.get("n"): item.get("v", {})
            for item in resp.get("d", [])
            if isinstance(item, dict) and item.get("n")
        }
    except Exception:
        logger.exception("OPENING_MOVE_QUOTES_FAILED")
        return {}


def _freeze_instant(trading_date: str, now: datetime) -> datetime:
    """The information boundary: 09:13:00 IST on the trading date, or `now` if
    the run is earlier (a 09:11:30 run may only use what exists at 09:11:30).
    A manual run after 09:13 still freezes AT 09:13 — a late run must not gain
    access to information the scheduled run could not have had."""
    boundary = datetime.strptime(trading_date, "%Y-%m-%d").replace(
        hour=9, minute=13, second=0, tzinfo=IST)
    return min(now, boundary)


def _parse_iso(value: Any) -> datetime | None:
    """Best-effort ISO8601 → aware datetime (IST when naive). None if unusable —
    the ledger then records the input as unstamped rather than inventing a time."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(value[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt


def _json_or_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _dte_effective(trading_date: str, expiry_iso: str | None, params: dict) -> float | None:
    try:
        days = (datetime.strptime(expiry_iso, "%Y-%m-%d").date()
                - datetime.strptime(trading_date, "%Y-%m-%d").date()).days
        return max(days, 0) + float(params["dteIntradayFraction"])
    except (TypeError, ValueError):
        return None


async def _prev_session_candle(symbol: str, trading_date: str) -> dict[str, Any] | None:
    """Last stored candle for an option symbol STRICTLY BEFORE trading_date —
    the previous session's close and volume, with its own bar timestamp as the
    as-of stamp. Read-only against the existing `candles` table."""
    from db.database import get_db_connection
    try:
        async with get_db_connection() as db:
            async with db.execute(
                "SELECT timestamp, close, volume FROM candles "
                "WHERE symbol = ? AND substr(timestamp,1,10) < ? "
                "ORDER BY timestamp DESC LIMIT 1",
                (symbol, trading_date),
            ) as cur:
                row = await cur.fetchone()
        return dict(row) if row else None
    except Exception:
        logger.exception("OPENING_MOVE_PREV_CANDLE_FAILED | symbol=%s", symbol)
        return None


async def load_prev_session_baseline(
    index: str, trading_date: str, strikes: list[dict[str, Any]], side: str,
    prev_close: float | None = None,
) -> dict[str, Any]:
    """Assemble the PREVIOUS-SESSION option baseline for the S1–S5 legs on
    `side`, merging every source this repo already persists:

      1. Fyers option chain read pre-open. Per Fyers' own documentation these
         values do not refresh while the market is closed, so pre-open they ARE
         the previous session's — the richest single source (LTP, IV, Greeks,
         OI, OI change, volume). Labelled PREV_SESSION unless freshness is
         empirically proven.
      2. The AI context pack built at 15:45 last session — per-strike OI and
         OI change, ATM IV, and the spot the pack was built at. Carries a real
         as-of stamp (the pack's trading date).
      3. The `candles` table — previous-session close and volume per option
         symbol, stamped with the bar timestamp.

    Returns {legs: {label: {...}}, packSpot, packAtmIv, packDate, chainRaw,
    sources}. Never raises.
    """
    from app.models.fyers_model import fetch_option_chain_with_greeks
    out: dict[str, Any] = {"legs": {}, "packSpot": None, "packAtmIv": None,
                           "packDate": None, "chainRaw": None, "sources": [],
                           "chainUnderlying": None, "prevClose": prev_close}

    # (1) chain — pre-open read, treated as previous-session values.
    index_sym = _INDEX_SYMBOL.get(index)
    if index_sym:
        chain = await _call_broker(fetch_option_chain_with_greeks, index_sym, 15,
                                   timeout=CHAIN_TIMEOUT_SEC, label="chain_baseline",
                                   default=None)
        if chain and chain.get("strikes"):
            out["chainRaw"] = chain
            # The spot the chain's OWN premiums belong to. Inverting a chain
            # premium at any other spot puts ITM legs below intrinsic and the
            # solver returns 0 — silently deleting exactly the high-delta
            # candidates MAX MOVEMENT would rank first.
            out["chainUnderlying"] = chain.get("underlying")
            out["sources"].append("FYERS_CHAIN_PREOPEN")

    # (2) previous session's AI context pack.
    try:
        from db.ai_models import get_latest_context_pack
        prev_date = (datetime.strptime(trading_date, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        pack = await get_latest_context_pack(trading_date, index) or \
            await get_latest_context_pack(prev_date, index)
        if pack:
            payload = pack.get("payload_json") or {}
            if isinstance(payload, str):
                payload = json.loads(payload)
            chain_sec = payload.get("chain") or {}
            out["packSpot"] = chain_sec.get("spotPrice")
            out["packAtmIv"] = ((chain_sec.get("atmIv") or {}).get("atmIv")
                                if isinstance(chain_sec.get("atmIv"), dict)
                                else chain_sec.get("atmIv"))
            out["packDate"] = pack.get("trading_date")
            out["packOi"] = {float(r["strike"]): r
                             for r in (chain_sec.get("strikeOi") or [])
                             if r.get("strike") is not None}
            out["sources"].append("AI_CONTEXT_PACK")
    except Exception:
        logger.exception("OPENING_MOVE_PACK_LOAD_FAILED")

    # (3) per-leg previous-session candle + merge.
    pack_oi = out.get("packOi") or {}
    for s in strikes:
        label = s.get("label")
        strike = float(s.get("strike") or 0)
        symbol = s.get("ceSymbol" if side == "CE" else "peSymbol")
        leg: dict[str, Any] = {"label": label, "strike": strike, "symbol": symbol}

        chain_leg = {}
        if out["chainRaw"]:
            chain_leg = (out["chainRaw"].get("strikes", {}).get(strike) or {}).get(side) or {}
        candle = await _prev_session_candle(symbol, trading_date) if symbol else None

        leg["chain"] = chain_leg or None
        leg["candle"] = candle
        oi_row = pack_oi.get(strike) or {}
        leg["packOi"] = (oi_row.get("ceOi") if side == "CE" else oi_row.get("peOi"))
        leg["packOiChg"] = (oi_row.get("ceOiChgReported") if side == "CE"
                            else oi_row.get("peOiChgReported"))
        if leg["packOiChg"] is None:
            leg["packOiChg"] = (oi_row.get("ceOiChgVsPrevPack") if side == "CE"
                                else oi_row.get("peOiChgVsPrevPack"))
        out["legs"][label] = leg
    return out


def verify_chain_freshness(baseline: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    """Empirical test of whether the pre-open chain refreshed at all.

    Compares each chain LTP against the same leg's previous-session candle
    close. Matching values prove the chain did NOT refresh (Fyers' documented
    closed-market behaviour). The verdict is recorded every session so the
    optional live path can later be enabled on evidence rather than belief.
    """
    eps = float(params["chainStaleEpsilonPts"])
    compared = matched = 0
    for leg in baseline.get("legs", {}).values():
        chain, candle = leg.get("chain"), leg.get("candle")
        if not chain or not candle:
            continue
        c_ltp, k_close = chain.get("ltp"), candle.get("close")
        if c_ltp is None or k_close is None:
            continue
        compared += 1
        if abs(float(c_ltp) - float(k_close)) <= eps:
            matched += 1
    if compared == 0:
        return {"verdict": "UNKNOWN", "compared": 0, "matched": 0,
                "reason": "no leg had both a chain LTP and a previous-session close"}
    if matched == compared:
        return {"verdict": "STALE_CONFIRMED", "compared": compared, "matched": matched,
                "reason": "every chain LTP equals the previous-session close"}
    if matched == 0:
        return {"verdict": "DIFFERS_FROM_PREV_CLOSE", "compared": compared, "matched": matched,
                "reason": "chain differs from previous close — may be live, NOT proven"}
    return {"verdict": "MIXED", "compared": compared, "matched": matched,
            "reason": "some legs match the previous close, some differ"}


async def fetch_prev_day_levels(index: str, trading_date: str) -> dict[str, float] | None:
    """Prior-session H/L/C from daily bars (the backend has no other S/R
    source). None on failure — the model flags LEVELS_UNAVAILABLE."""
    from app.models.fyers_model import fetch_symbol_history
    sym = _INDEX_SYMBOL.get(index)
    if not sym:
        return None
    try:
        start = (datetime.strptime(trading_date, "%Y-%m-%d") - timedelta(days=10)).strftime("%Y-%m-%d")
        bars = await fetch_symbol_history(sym, resolution="D", range_from=start, range_to=trading_date)
        prior = [b for b in bars if (b.get("date") or "")[:10] < trading_date]
        if not prior:
            return None
        last = prior[-1]
        # The backend has no support/resistance model, so these are derived
        # here from the previous session's own range: its high is the nearest
        # overhead supply, its low the nearest demand. Named explicitly because
        # the prediction consumes them as support/resistance, not as generic
        # "levels", and the audit ledger records them under those names.
        return {
            "resistance": last["high"],
            "support": last["low"],
            "prevClose": last["close"],
            "asOf": last.get("date"),
        }
    except Exception:
        logger.exception("OPENING_MOVE_LEVELS_FAILED")
        return None


def _leg_sensitivity(
    leg_baseline: dict[str, Any],
    side: str,
    strike: float,
    spot_today: float,
    baseline_spots: dict[str, float | None],
    dte_eff: float | None,
    chain_is_live: bool,
    info: "omm.InformationSet",
) -> tuple[dict[str, Any] | None, str, list[str]]:
    """Option sensitivities for one leg, sourced from the PREVIOUS session.

    Order of preference, every step stamped into the ledger:
      1. Chain-reported IV + Greeks (labelled PREV_SESSION unless freshness was
         empirically proven and the live path is enabled).
      2. IV inverted by Black-Scholes from the previous session's premium AT
         THE SPOT IT TRADED AT, then Greeks computed at today's pre-open spot.

    `baseline_spots` maps each premium source to the spot THAT source's premium
    belongs to ({"chain": chain underlying, "candle": previous close}). Pairing a
    premium with any other spot puts ITM legs below intrinsic, so
    calc_implied_volatility returns 0 and the leg silently disappears — and the
    legs lost that way are the high-delta ones MAX MOVEMENT ranks first, which
    biases the whole ranking toward OTM. Equally, neither may be confused with
    `spot_today`: inverting a previous-session premium at a gapped-open spot
    fails the same way on exactly the gap mornings this feature measures.
    """
    from app.ai_intel.forecast.greeks import greeks_from_market

    flags: list[str] = []
    label = leg_baseline.get("label")
    chain = leg_baseline.get("chain") or {}
    candle = leg_baseline.get("candle") or {}
    category = omm.CAT_PREV_SESSION

    # Previous-session premium: chain LTP, else the previous session's close.
    # `prem_spot_key` tracks WHICH spot this premium belongs to — the two must
    # travel together through the IV inversion below.
    ref_premium = chain.get("ltp")
    prem_source, prem_as_of, prem_spot_key = "FYERS_CHAIN_PREOPEN", None, "chain"
    if ref_premium is None and candle:
        ref_premium = candle.get("close")
        prem_source = "PREV_SESSION_CANDLE"
        prem_as_of = candle.get("timestamp")
        prem_spot_key = "candle"
    ref_premium = info.record(
        f"{label}.prevSessionPremium", ref_premium,
        source=prem_source, category=category, as_of=prem_as_of,
    )

    # (1) chain-reported IV + Greeks.
    iv, delta = chain.get("iv"), chain.get("delta")
    if iv and delta is not None:
        src = "FYERS_CHAIN_GREEKS_LIVE" if chain_is_live else "FYERS_CHAIN_GREEKS_PREV_SESSION"
        info.record(f"{label}.iv", float(iv), source=src, category=category)
        info.record(f"{label}.greeks", "chain-reported", source=src, category=category)
        flags.append("GREEKS_FROM_CHAIN" if chain_is_live else "GREEKS_FROM_CHAIN_PREV_SESSION")
        return ({
            "iv": float(iv),
            "delta": float(delta),
            "gamma": float(chain.get("gamma") or 0.0),
            "theta_per_day": float(chain.get("theta") or 0.0),
            "vega_per_pct": float(chain.get("vega") or 0.0),
            "price": None,
        }, src, flags)

    # (2) Black-Scholes from the previous session's premium.
    if not ref_premium or ref_premium <= 0 or dte_eff is None:
        return None, "UNAVAILABLE", ["NO_PREV_SESSION_PREMIUM"]
    matched_spot = baseline_spots.get(prem_spot_key)
    invert_spot = matched_spot if (matched_spot and matched_spot > 0) else spot_today
    if matched_spot:
        flags.append(f"IV_INVERTED_AT_{prem_spot_key.upper()}_SPOT")
    else:
        flags.append("BASELINE_SPOT_UNAVAILABLE")
    # European inversion — NIFTY options cannot be exercised early, so a
    # deep-ITM put legitimately prices below K - S. See omm.implied_vol.
    iv_c = omm.implied_vol(invert_spot, strike, ref_premium, dte_eff, side)
    if not iv_c or iv_c <= 0:
        # At or below the arbitrage-free European floor — no volatility explains
        # this quote. Honestly unusable; the leg is dropped, not guessed at.
        floor = omm.european_price_floor(side, invert_spot, strike,
                                         (dte_eff or 0) / 365.0)
        info.record(f"{label}.iv", None, source="COMPUTED_BS_FROM_PREV_SESSION_PREMIUM",
                    category=category, as_of=prem_as_of,
                    note=f"no solution at {prem_spot_key} spot {invert_spot}: "
                         f"premium {ref_premium} <= European floor {floor:.2f}")
        return None, "UNAVAILABLE", flags + ["IV_SOLVER_FAILED"]
    info.record(f"{label}.iv", iv_c, source="COMPUTED_BS_FROM_PREV_SESSION_PREMIUM",
                category=category, as_of=prem_as_of,
                note=f"Black-Scholes inversion at the {prem_spot_key} spot {invert_spot}")
    g = greeks_from_market(spot_today, strike, iv_c, dte_eff, side)
    if g is None:
        return None, "UNAVAILABLE", ["GREEKS_UNAVAILABLE"]
    g["iv"] = iv_c
    flags.append("GREEKS_COMPUTED_BS")
    return g, "COMPUTED_BS", flags


async def run_prediction(
    index: str,
    trading_date: str,
    now: datetime | None = None,
    *,
    trigger_type: str = "SCHEDULED",
    prev_day_levels: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Build + persist the pre-open prediction. Returns the persisted payload,
    or {"status": "RETRY", "reason": ...} when a required upstream row isn't
    written yet (scheduler retries until the 09:13 deadline). Never raises."""
    try:
        async with _predict_lock:
            return await _run_prediction_inner(
                index, trading_date, now or _now_ist(),
                trigger_type=trigger_type, prev_day_levels=prev_day_levels,
            )
    except Exception as exc:
        logger.exception("OPENING_MOVE_PREDICT_ERROR | index=%s", index)
        payload = {
            "tradingDate": trading_date, "index": index, "status": "ERROR",
            "triggerType": trigger_type, "error": f"{type(exc).__name__}: {exc}",
            "probabilityBasis": "MODEL_UNCALIBRATED",
        }
        try:
            await upsert_prediction(payload)
        except Exception:
            logger.exception("OPENING_MOVE_PREDICT_PERSIST_FAILED")
        return payload


async def _run_prediction_inner(
    index: str, trading_date: str, now: datetime, *,
    trigger_type: str, prev_day_levels: dict[str, float] | None,
) -> dict[str, Any]:
    from db.ai_models import get_latest_prediction
    from app.services import strike_selection_master as sm
    from app.ai_intel.features.preopen_source import fetch_indicative_open

    params = omm.load_params()
    inputs: dict[str, Any] = {}

    # The information boundary. Everything below is recorded against this
    # instant; anything stamped later is refused by the ledger.
    freeze_at = _freeze_instant(trading_date, now)
    info = omm.InformationSet(freeze_at=freeze_at)

    # ── 1. TODAY's pre-market NIFTY state ────────────────────────────────────
    # Direction/confidence: the existing AI Phase-1 call (read-only).
    phase1 = await get_latest_prediction(index, 1, trading_date)
    if phase1 is None:
        return {"status": "RETRY", "reason": "NO_DIRECTION"}
    direction = phase1.get("direction")
    confidence = phase1.get("confidence_calibrated")
    if confidence is None:
        confidence = phase1.get("confidence_raw")
    p1_as_of = _parse_iso(phase1.get("created_at"))
    direction = info.record("aiDirection", direction, source="AI_PHASE1",
                            category=omm.CAT_PREMARKET_TODAY, as_of=p1_as_of)
    confidence = info.record("aiConfidence", confidence, source="AI_PHASE1",
                             category=omm.CAT_PREMARKET_TODAY, as_of=p1_as_of)
    inputs["phase1"] = {"direction": direction, "confidence": confidence,
                        "predictionId": phase1.get("id"), "createdAt": phase1.get("created_at")}

    # Expected move + invalidation come from the same Phase-1 call.
    risk = _json_or_dict(phase1.get("risk_json"))
    invalidation = info.record("invalidationLevel", risk.get("invalidationLevel"),
                               source="AI_PHASE1_RISK", category=omm.CAT_PREMARKET_TODAY,
                               as_of=p1_as_of)
    expected_move_pts = info.record("expectedMovePts", risk.get("expectedMovePts"),
                                    source="AI_PHASE1_RISK", category=omm.CAT_PREMARKET_TODAY,
                                    as_of=p1_as_of)

    # Strikes — Strike Selection Master row (read-only).
    master = await sm.get_current(index, trading_date)
    strikes = (master or {}).get("strikes") or []
    if not strikes:
        return {"status": "RETRY", "reason": "NO_STRIKES"}
    expiry = (master or {}).get("expiry")
    info.record("selectedStrikes", [s.get("strike") for s in strikes],
                source=f"STRIKE_MASTER:{(master or {}).get('source')}",
                category=omm.CAT_PREMARKET_TODAY,
                as_of=_parse_iso((master or {}).get("updated_at") or (master or {}).get("created_at")))
    inputs["strikeMaster"] = {"source": (master or {}).get("source"), "expiry": expiry}

    # Pre-open NIFTY value + previous close + gap.
    indicative = await fetch_indicative_open(index)
    index_sym = _INDEX_SYMBOL.get(index)
    idx_quote = ((await _call_broker(_quotes_map, [index_sym], timeout=QUOTES_TIMEOUT_SEC,
                                     label="index_quote", default={})).get(index_sym, {})
                 if index_sym else {})
    prev_close = info.record("prevClose", idx_quote.get("prev_close_price"),
                             source="FYERS_QUOTE.prev_close_price",
                             category=omm.CAT_PREV_SESSION)
    spot_ref, spot_source, gap_pts = None, None, None
    if indicative and indicative.get("price"):
        spot_ref = float(indicative["price"])
        spot_source = indicative.get("source")
        spot_ref = info.record("preOpenNifty", spot_ref, source=spot_source or "PREOPEN",
                               category=omm.CAT_PREMARKET_TODAY, as_of=now)
        if prev_close and spot_ref is not None:
            gap_pts = spot_ref - float(prev_close)
    elif prev_close:
        # No indicative open. The gap is UNKNOWN, not zero — persisting 0.0
        # would read downstream as "flat open confirmed" and invent data this
        # module promises never to invent. Left None → GAP_UNAVAILABLE.
        spot_ref = float(prev_close)
        spot_source = "PREV_CLOSE_FALLBACK"
        gap_pts = None
        inputs.setdefault("flags", []).append("SPOT_FALLBACK_PREV_CLOSE")
    info.record("gapPts", round(gap_pts, 2) if gap_pts is not None else None,
                source="DERIVED(preOpenNifty - prevClose)", category=omm.CAT_DERIVED,
                as_of=now if gap_pts is not None else None)
    gap_pct = (gap_pts / float(prev_close) * 100.0) if (gap_pts is not None and prev_close) else None
    info.record("gapPct", round(gap_pct, 3) if gap_pct is not None else None,
                source="DERIVED", category=omm.CAT_DERIVED)
    inputs["spot"] = {"spotRef": spot_ref, "source": spot_source,
                      "prevClose": prev_close, "gapPts": gap_pts, "gapPct": gap_pct}
    if spot_ref is not None and prev_close is None:
        inputs.setdefault("flags", []).append("PREV_CLOSE_UNAVAILABLE")

    # Support / resistance (previous session's range).
    levels = prev_day_levels or {}
    info.record("support", levels.get("support"), source="PREV_SESSION_DAILY_BAR.low",
                category=omm.CAT_PREV_SESSION, as_of=_parse_iso(levels.get("asOf")))
    info.record("resistance", levels.get("resistance"), source="PREV_SESSION_DAILY_BAR.high",
                category=omm.CAT_PREV_SESSION, as_of=_parse_iso(levels.get("asOf")))

    side = "CE" if direction == "UP" else ("PE" if direction == "DOWN" else None)
    dte_eff = _dte_effective(trading_date, expiry, params)

    # Pre-open bid/ask, where the exchange serves any (options usually do not
    # quote pre-open — absence is recorded, never invented).
    leg_syms = [s.get(k) for s in strikes for k in ("ceSymbol", "peSymbol") if s.get(k)]
    leg_quotes = (await _call_broker(_quotes_map, leg_syms, timeout=QUOTES_TIMEOUT_SEC,
                                     label="leg_quotes", default={})) if leg_syms else {}
    inputs["quotes"] = {"requested": len(leg_syms), "received": len(leg_quotes)}

    # ── 2. PREVIOUS-SESSION option baseline ──────────────────────────────────
    baseline: dict[str, Any] = {"legs": {}}
    freshness = {"verdict": "NOT_ATTEMPTED"}
    chain_is_live = False
    if side:
        baseline = await load_prev_session_baseline(index, trading_date, strikes, side,
                                                    prev_close=prev_close)
        freshness = verify_chain_freshness(baseline, params)
        # The optional live path: only ever taken when the operator has enabled
        # it AND this session's evidence says the chain actually moved. Fyers
        # documents that it may not refresh while closed, so the default is off.
        chain_is_live = bool(params.get("useLiveChainGreeks")) and \
            freshness["verdict"] == "DIFFERS_FROM_PREV_CLOSE"
        info.record("chainFreshness", freshness["verdict"],
                    source="EMPIRICAL(chain LTP vs prev-session close)",
                    category=omm.CAT_DERIVED, note=freshness.get("reason"))
        if baseline.get("packDate"):
            info.record("contextPack", baseline["packDate"], source="AI_CONTEXT_PACK",
                        category=omm.CAT_PREV_SESSION,
                        as_of=_parse_iso(baseline.get("packDate")))
    inputs["baseline"] = {
        "sources": baseline.get("sources", []),
        "packDate": baseline.get("packDate"),
        "packSpot": baseline.get("packSpot"),
        "packAtmIv": baseline.get("packAtmIv"),
        "chainFreshness": freshness,
        "chainUsedAsLive": chain_is_live,
    }

    # Baseline spot: the spot the previous-session premiums traded at.
    # Each premium source keeps its OWN spot. Never collapse these into one
    # number — a chain premium inverted at the pack's or yesterday's spot puts
    # ITM legs below intrinsic and deletes them from the ranking.
    baseline_spots = {
        "chain": baseline.get("chainUnderlying") or baseline.get("packSpot") or prev_close,
        "candle": prev_close or baseline.get("packSpot"),
    }
    info.record("baselineSpotChain", baseline_spots["chain"],
                source="FYERS_CHAIN_PREOPEN.underlying", category=omm.CAT_PREV_SESSION)
    info.record("baselineSpotCandle", baseline_spots["candle"],
                source="PREV_SESSION_CLOSE", category=omm.CAT_PREV_SESSION)

    # ATM IV from the baseline (never a live pre-open read).
    atm_iv, iv_source = None, None
    ladder = sorted(float(s["strike"]) for s in strikes if s.get("strike"))
    atm_strike = ladder[len(ladder) // 2] if len(ladder) >= 3 else None
    if side and atm_strike is not None and spot_ref is not None:
        atm_label = next((s.get("label") for s in strikes
                          if float(s.get("strike", 0)) == atm_strike), None)
        atm_leg = (baseline.get("legs") or {}).get(atm_label) or {}
        g, iv_source, _ = _leg_sensitivity(atm_leg, side, atm_strike, spot_ref,
                                           baseline_spots, dte_eff, chain_is_live, info)
        if g:
            atm_iv = g.get("iv")
    if atm_iv is None and baseline.get("packAtmIv"):
        atm_iv = float(baseline["packAtmIv"])
        iv_source = "AI_CONTEXT_PACK_ATM_IV"
        info.record("atmIv", atm_iv, source=iv_source, category=omm.CAT_PREV_SESSION,
                    as_of=_parse_iso(baseline.get("packDate")))

    # NO TRADE guards. Note `optionBaseline`, NOT `atmIv`: missing LIVE pre-open
    # Greeks/IV is expected and must never by itself produce NO_TRADE.
    has_baseline = bool(atm_iv) or any(
        (leg.get("chain") or leg.get("candle"))
        for leg in (baseline.get("legs") or {}).values()
    )
    availability = {
        "strikes": bool(strikes),
        "spotRef": spot_ref is not None,
        "optionBaseline": has_baseline,
    }
    reason = omm.no_trade_reason(direction, confidence, availability, params)

    payload: dict[str, Any] = {
        "tradingDate": trading_date,
        "index": index,
        "triggerType": trigger_type,
        "direction": direction,
        "confidence": round(confidence, 4) if confidence is not None else None,
        "optionSide": side,
        "spotRef": spot_ref,
        "spotSource": spot_source,
        "prevClose": prev_close,
        "gapPts": round(gap_pts, 2) if gap_pts is not None else None,
        "atmIvPct": round(atm_iv, 2) if atm_iv else None,
        "ivSource": iv_source,
        "probabilityBasis": "MODEL_UNCALIBRATED",
        "paramsVersion": params["version"],
        "inputs": inputs,
        "error": None,
    }

    if reason is not None and reason in ("DIRECTION_FLAT", "NO_DIRECTION"):
        # No side known — nothing to evaluate or capture.
        payload.update({"status": "NO_TRADE", "noTradeReason": reason, "candidates": [],
                        "informationSet": info.to_payload()})
        await upsert_prediction(payload)
        logger.warning("OPENING_MOVE_DECISION | status=NO_TRADE | reason=%s | index=%s",
                       reason, index)
        return payload

    # Side is known: score candidates even for LOW_CONFIDENCE / data-gap
    # NO_TRADE rows (when possible) so outcomes still teach the model.
    sigma = omm.sigma_1m_pts(spot_ref, atm_iv, params) if (
        spot_ref is not None and atm_iv) else None
    mu_info = (omm.expected_move_1m(direction, confidence or 0.0, sigma, gap_pts,
                                    prev_day_levels, spot_ref, params)
               if sigma is not None else None)

    candidates: list[dict[str, Any]] = []
    if sigma is not None and side:
        # Liquidity from the PREVIOUS session: chain OI/volume, else the pack's
        # per-strike OI, else the previous session's candle volume.
        raw_legs = []
        for s in strikes:
            label = s.get("label")
            sym = s.get("ceSymbol" if side == "CE" else "peSymbol")
            lb = (baseline.get("legs") or {}).get(label) or {}
            cl = lb.get("chain") or {}
            candle = lb.get("candle") or {}
            oi = cl.get("oi") if cl.get("oi") is not None else lb.get("packOi")
            oi_chg = cl.get("oich") if cl.get("oich") is not None else lb.get("packOiChg")
            vol = cl.get("volume") if cl.get("volume") is not None else candle.get("volume")
            info.record(f"{label}.oi", oi, source="FYERS_CHAIN_PREOPEN|AI_CONTEXT_PACK",
                        category=omm.CAT_PREV_SESSION)
            info.record(f"{label}.oiChange", oi_chg, source="FYERS_CHAIN_PREOPEN|AI_CONTEXT_PACK",
                        category=omm.CAT_PREV_SESSION)
            info.record(f"{label}.volume", vol, source="FYERS_CHAIN_PREOPEN|PREV_SESSION_CANDLE",
                        category=omm.CAT_PREV_SESSION,
                        as_of=_parse_iso(candle.get("timestamp")))
            raw_legs.append({"row": s, "label": label, "symbol": sym, "baseline": lb,
                             "quote": leg_quotes.get(sym) or {},
                             "oi": oi, "oiChange": oi_chg, "volume": vol})
        max_oi = max((l["oi"] for l in raw_legs if l["oi"]), default=None)
        max_vol = max((l["volume"] for l in raw_legs if l["volume"]), default=None)

        for leg in raw_legs:
            s = leg["row"]
            strike = float(s.get("strike", 0))
            q = leg["quote"]
            g, g_source, g_flags = _leg_sensitivity(
                leg["baseline"], side, strike, spot_ref, baseline_spots,
                dte_eff, chain_is_live, info)
            if g is None:
                candidates.append({
                    "label": leg["label"], "strike": strike, "symbol": leg["symbol"],
                    "viable": False, "rankMax": None, "rankRisk": None,
                    "flags": g_flags, "greeksSource": "UNAVAILABLE",
                })
                continue
            # Open-premium estimate: the baseline IV repriced by Black-Scholes at
            # TODAY's pre-open spot — this is where the gap enters the premium.
            premium_est = g.get("price")
            prem_flags: list[str] = []
            if premium_est is None:
                from app.ai_intel.forecast.greeks import greeks_from_market
                reprice = greeks_from_market(spot_ref, strike, g["iv"], dte_eff, side)
                premium_est = reprice.get("price") if reprice else None
            baseline_premium = ((leg["baseline"].get("chain") or {}).get("ltp")
                                or (leg["baseline"].get("candle") or {}).get("close"))
            if premium_est is None:
                premium_est = baseline_premium
                prem_flags.append("PREMIUM_EST_PREV_SESSION_PREMIUM")
            # Pre-open bid/ask if the exchange served any (usually it does not).
            bid, ask = q.get("bid"), q.get("ask")
            spread = (ask - bid) if (bid and ask and ask > bid > 0) else None
            if spread is not None:
                info.record(f"{leg['label']}.spread", spread, source="FYERS_QUOTE_PREOPEN",
                            category=omm.CAT_PREMARKET_TODAY, as_of=now)
            else:
                info.record(f"{leg['label']}.spread", None, source="FYERS_QUOTE_PREOPEN",
                            category=omm.CAT_PREMARKET_TODAY,
                            note="no pre-open bid/ask — options rarely quote before 09:15")
            scored = omm.score_candidate(
                delta=g["delta"], gamma=g["gamma"],
                vega_per_pct=g["vega_per_pct"], theta_per_day=g["theta_per_day"],
                premium_open_est=premium_est or 0.0, spread_pts=spread,
                oi_score=(leg["oi"] / max_oi) if (leg["oi"] and max_oi) else None,
                vol_score=(leg["volume"] / max_vol) if (leg["volume"] and max_vol) else None,
                iv_pct=g["iv"], atm_iv_pct=atm_iv,
                mu_fav=mu_info["muFavPts"], sigma=sigma, params=params,
            )
            scored.update({
                "label": leg["label"], "strike": strike, "symbol": leg["symbol"],
                "premiumOpenEst": round(premium_est, 2) if premium_est else None,
                "baselinePremium": baseline_premium,
                "delta": round(g["delta"], 4), "gamma": round(g["gamma"], 6),
                "theta": round(g["theta_per_day"], 4),
                "vega": round(g["vega_per_pct"], 4),
                "iv": round(g["iv"], 2),
                "oi": leg["oi"], "oiChange": leg["oiChange"], "volume": leg["volume"],
                "bid": bid, "ask": ask,
                "spreadSource": "QUOTED" if spread is not None else "ESTIMATED",
                # Descriptive geometry, all against TODAY's pre-open spot.
                "intrinsicValue": round(omm.intrinsic_value(side, strike, spot_ref), 2),
                "extrinsicValue": omm.extrinsic_value(side, strike, spot_ref, premium_est),
                "distanceFromSpot": round(strike - spot_ref, 2),
                "distanceFromAtm": (round(strike - atm_strike, 2)
                                    if atm_strike is not None else None),
                "moneyness": omm.classify_moneyness(side, strike, spot_ref, atm_strike),
                "greeksSource": g_source,
                "baselineCategory": omm.CAT_PREV_SESSION,
            })
            scored["flags"] = scored["flags"] + g_flags + prem_flags
            candidates.append(scored)

    max_w, risk_w = omm.rank_candidates(candidates)
    if reason is None and max_w is None:
        reason = "NO_VIABLE_CANDIDATES"

    payload.update({
        "status": "NO_TRADE" if reason else "TRADE",
        "noTradeReason": reason,
        "sigma1mPts": round(sigma, 2) if sigma is not None else None,
        "mu1mPts": round(mu_info["muFavPts"], 2) if mu_info else None,
        "expectedMove1mPts": round(mu_info["muFavPts"], 2) if mu_info else None,
        "moveFlags": mu_info["flags"] if mu_info else [],
        "maxMoveWinner": max_w,
        "riskAdjWinner": risk_w,
        "candidates": candidates,
        "support": levels.get("support"),
        "resistance": levels.get("resistance"),
        "invalidationLevel": invalidation,
        "expectedMovePts": expected_move_pts,
        "gapPct": round(gap_pct, 3) if gap_pct is not None else None,
        "baselineSource": ",".join(baseline.get("sources", [])) or None,
        "chainFreshness": freshness.get("verdict"),
        "chainUsedAsLive": chain_is_live,
        # The auditable 09:13 boundary: every input, its source and its as-of.
        "informationSet": info.to_payload(),
    })
    await upsert_prediction(payload)
    logger.warning(
        "OPENING_MOVE_DECISION | status=%s | reason=%s | index=%s | side=%s | "
        "maxMove=%s | riskAdj=%s | sigma=%s | mu=%s | ivSource=%s | "
        "baseline=%s | chainFreshness=%s | freezeAt=%s | boundaryViolations=%s",
        payload["status"], reason, index, side, max_w, risk_w,
        payload["sigma1mPts"], payload["mu1mPts"], iv_source,
        payload["baselineSource"], freshness.get("verdict"),
        freeze_at.isoformat(), info.violations,
    )
    return payload


# ── Outcome capture ──────────────────────────────────────────────────────────
async def capture_outcomes(index: str, trading_date: str) -> dict[str, Any]:
    """1Hz sampler: from 09:15:00 to 09:20:05 IST, one fetch_quotes call per
    second for ALL candidate legs (both CE and PE of every S1–S5 strike — one
    call, well under the 50-symbol limit, no semaphore). Computes 1m/3m/5m
    actuals per leg and persists them. Never raises."""
    try:
        from app.services import strike_selection_master as sm
        master = await sm.get_current(index, trading_date)
        strikes = (master or {}).get("strikes") or []
        legs = [(s.get("label"), ot, s.get("ceSymbol" if ot == "CE" else "peSymbol"))
                for s in strikes for ot in ("CE", "PE")]
        legs = [l for l in legs if l[2]]
        if not legs:
            return {"status": "SKIPPED", "reason": "NO_SYMBOLS"}
        symbols = [sym for _, _, sym in legs]

        open_dt = _now_ist().replace(
            hour=MARKET_OPEN_HMS[0], minute=MARKET_OPEN_HMS[1],
            second=MARKET_OPEN_HMS[2], microsecond=0)
        wait = (open_dt - _now_ist()).total_seconds()
        if wait > 0:
            await asyncio.sleep(wait)
        elif wait < -LATE_ARM_TOLERANCE_SEC:
            # Armed after the open (restart mid-window). Sampling from here would
            # anchor openPremium to a mid-window price and emit SAMPLER_1S rows
            # that then suppress the candle fallback — a false miss recorded as
            # real data. Bail loudly so the 09:21:30 fallback owns the capture.
            logger.warning("OPENING_MOVE_SAMPLER_LATE_ARM | lateBy=%.1fs — "
                           "deferring to candle fallback", -wait)
            return {"status": "SKIPPED", "reason": "LATE_ARM"}

        series: dict[str, list[tuple[float, float]]] = {sym: [] for sym in symbols}
        # A leg's first accepted sample must be a REAL today-session trade.
        # Options have no pre-open session: at 09:15:00.0 `lp` is still
        # yesterday's last trade, and anchoring openPremium to it would fold the
        # entire overnight gap into movePts/MFE and fire phantom +10/+15 hits.
        # Same guard the runner uses for the WS snapshot (CLAUDE.md "Broker
        # snapshot corruption guard"): volume traded today > 0.
        session_open: dict[str, bool] = {sym: False for sym in symbols}
        while True:
            t = (_now_ist() - open_dt).total_seconds()
            if t > SAMPLER_END_SECONDS:
                break
            qm = await _call_broker(_quotes_map, symbols,
                                    timeout=SAMPLER_QUOTES_TIMEOUT_SEC,
                                    label="sampler_quotes", default={})
            for sym, v in qm.items():
                if sym not in series:
                    continue
                lp = v.get("lp")
                if not lp or lp <= 0:
                    continue
                if not session_open[sym]:
                    if not (v.get("volume") or 0) > 0:
                        continue  # still yesterday's print — not a today tick
                    session_open[sym] = True
                series[sym].append((t, float(lp)))
            await asyncio.sleep(SAMPLER_INTERVAL_SEC)

        rows = []
        for label, ot, sym in legs:
            for o in omm.compute_outcomes(series.get(sym, [])):
                o.update({"tradingDate": trading_date, "index": index,
                          "label": label, "optionType": ot, "symbol": sym,
                          "captureSource": "SAMPLER_1S"})
                rows.append(o)
        await upsert_outcomes(rows)
        logger.warning("OPENING_MOVE_OUTCOMES | source=SAMPLER_1S | legs=%s | rows=%s",
                       len(legs), len(rows))
        return {"status": "OK", "rows": len(rows)}
    except Exception:
        logger.exception("OPENING_MOVE_SAMPLER_FAILED")
        return {"status": "ERROR"}


async def capture_outcomes_fallback(index: str, trading_date: str) -> dict[str, Any]:
    """Post-09:21 recovery when the sampler produced nothing (restart during
    the window, quotes outage): 1-min candles per leg (serialized history calls
    are fine after open). Minute-resolution MFE/MAE from bar H/L; time-to-target
    is unknowable inside a bar and stays None. Never raises."""
    try:
        existing = await get_outcomes(trading_date, index)
        if any(o.get("captureSource") == "SAMPLER_1S" for o in existing):
            return {"status": "SKIPPED", "reason": "SAMPLER_ALREADY_CAPTURED"}
        from app.services import strike_selection_master as sm
        from app.models.fyers_model import fetch_symbol_history
        master = await sm.get_current(index, trading_date)
        strikes = (master or {}).get("strikes") or []
        legs = [(s.get("label"), ot, s.get("ceSymbol" if ot == "CE" else "peSymbol"))
                for s in strikes for ot in ("CE", "PE")]
        legs = [l for l in legs if l[2]]
        rows = []
        for label, ot, sym in legs:
            bars = await fetch_symbol_history(sym, resolution="1",
                                              range_from=trading_date, range_to=trading_date)
            window = []
            for b in bars:
                try:
                    bt = datetime.fromisoformat(b["date"])
                    sec = (bt.hour - 9) * 3600 + (bt.minute - 15) * 60 + bt.second
                except (KeyError, ValueError):
                    continue
                if 0 <= sec <= 300:
                    window.append((sec, b))
            if not window:
                continue
            window.sort()
            open_premium = window[0][1]["open"]
            for h in (60, 180, 300):
                in_h = [(sec, b) for sec, b in window if sec < h]
                if not in_h:
                    continue
                mfe = max(b["high"] for _, b in in_h) - open_premium
                mae = min(b["low"] for _, b in in_h) - open_premium
                rows.append({
                    "tradingDate": trading_date, "index": index, "label": label,
                    "optionType": ot, "symbol": sym, "horizonS": h,
                    "openPremium": round(open_premium, 2),
                    "premiumAt": round(in_h[-1][1]["close"], 2),
                    "movePts": round(in_h[-1][1]["close"] - open_premium, 2),
                    "mfePts": round(mfe, 2), "maePts": round(mae, 2),
                    "hit10": mfe >= 10.0, "hit15": mfe >= 15.0,
                    "tt10S": None, "tt15S": None, "samples": len(in_h),
                    "captureSource": "CANDLES_FALLBACK",
                })
        await upsert_outcomes(rows)
        logger.warning("OPENING_MOVE_OUTCOMES | source=CANDLES_FALLBACK | rows=%s", len(rows))
        return {"status": "OK", "rows": len(rows)}
    except Exception:
        logger.exception("OPENING_MOVE_FALLBACK_FAILED")
        return {"status": "ERROR"}
