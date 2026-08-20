"""Opening Move Strike — orchestration (all I/O). Advisory-only.

Predicts, before 09:13 IST, which S1–S5 leg (CE if AI direction UP, PE if
DOWN) is most likely to make +10..+15 premium points in the first minute after
the 09:15 open, then captures per-second actuals for ALL 10 candidate legs
(counterfactual learning) at 1m/3m/5m horizons.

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


def _dte_effective(trading_date: str, expiry_iso: str | None, params: dict) -> float | None:
    try:
        days = (datetime.strptime(expiry_iso, "%Y-%m-%d").date()
                - datetime.strptime(trading_date, "%Y-%m-%d").date()).days
        return max(days, 0) + float(params["dteIntradayFraction"])
    except (TypeError, ValueError):
        return None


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
        return {"prevHigh": last["high"], "prevLow": last["low"], "prevClose": last["close"]}
    except Exception:
        logger.exception("OPENING_MOVE_LEVELS_FAILED")
        return None


def _leg_greeks(
    chain: dict[str, Any] | None,
    strike: float,
    side: str,
    spot_ref: float,
    dte_eff: float | None,
    ref_premium: float | None,
    iv_spot: float | None = None,
) -> tuple[dict[str, Any] | None, str, list[str]]:
    """Greeks + IV for one leg: broker chain first, computed BS fallback.
    Returns (greeks_dict|None, source, flags). greeks_dict keys follow
    greeks_from_market: price, delta, gamma, theta_per_day, vega_per_pct + iv.

    `iv_spot` is the spot the reference premium was TRADED at (previous close);
    `spot_ref` is today's indicative open. They differ on a gap day and must not
    be mixed: inverting yesterday's premium against today's gapped spot makes
    every ITM leg look cheaper than intrinsic, so calc_implied_volatility
    returns 0 and the whole prediction dies with NO_IV on exactly the gap
    mornings this feature exists to measure."""
    flags: list[str] = []
    if chain:
        leg = (chain.get("strikes", {}).get(strike) or {}).get(side) or {}
        iv = leg.get("iv")
        delta = leg.get("delta")
        if iv and delta is not None:
            return ({
                "iv": float(iv),
                "delta": float(delta),
                "gamma": float(leg.get("gamma") or 0.0),
                "theta_per_day": float(leg.get("theta") or 0.0),
                "vega_per_pct": float(leg.get("vega") or 0.0),
                "price": None,  # broker chain has no repriced value; filled below
            }, "FYERS_CHAIN_GREEKS", flags)
    # Computed fallback: invert IV from the reference premium AT THE SPOT THAT
    # premium was traded at (prev close), then reprice/Greek at today's spot.
    from app.models.indicator_model import calc_implied_volatility
    from app.ai_intel.forecast.greeks import greeks_from_market
    if ref_premium is None or ref_premium <= 0 or dte_eff is None:
        return None, "UNAVAILABLE", ["GREEKS_UNAVAILABLE"]
    invert_spot = iv_spot if (iv_spot and iv_spot > 0) else spot_ref
    if invert_spot != spot_ref:
        flags.append("IV_INVERTED_AT_PREV_CLOSE")
    iv = calc_implied_volatility(invert_spot, strike, ref_premium, dte_eff, side)
    if not iv or iv <= 0:
        return None, "UNAVAILABLE", ["IV_SOLVER_FAILED"]
    g = greeks_from_market(spot_ref, strike, iv, dte_eff, side)
    if g is None:
        return None, "UNAVAILABLE", ["GREEKS_UNAVAILABLE"]
    g["iv"] = iv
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
    from app.models.fyers_model import fetch_option_chain_with_greeks

    params = omm.load_params()
    inputs: dict[str, Any] = {}

    # 1. Direction — the existing AI Phase-1 call (read-only, never re-derived).
    phase1 = await get_latest_prediction(index, 1, trading_date)
    if phase1 is None:
        return {"status": "RETRY", "reason": "NO_DIRECTION"}
    direction = phase1.get("direction")
    confidence = phase1.get("confidence_calibrated")
    if confidence is None:
        confidence = phase1.get("confidence_raw")
    inputs["phase1"] = {"direction": direction, "confidence": confidence,
                        "predictionId": phase1.get("id")}

    # 2. Strikes — Strike Selection Master row (read-only).
    master = await sm.get_current(index, trading_date)
    strikes = (master or {}).get("strikes") or []
    if not strikes:
        return {"status": "RETRY", "reason": "NO_STRIKES"}
    expiry = (master or {}).get("expiry")
    inputs["strikeMaster"] = {"source": (master or {}).get("source"), "expiry": expiry}

    # 3. Spot reference + previous close.
    indicative = await fetch_indicative_open(index)
    index_sym = _INDEX_SYMBOL.get(index)
    idx_quote = ((await _call_broker(_quotes_map, [index_sym], timeout=QUOTES_TIMEOUT_SEC,
                                     label="index_quote", default={})).get(index_sym, {})
                 if index_sym else {})
    prev_close = idx_quote.get("prev_close_price")
    spot_ref, spot_source, gap_pts = None, None, None
    if indicative and indicative.get("price"):
        spot_ref = float(indicative["price"])
        spot_source = indicative.get("source")
        if prev_close:
            gap_pts = spot_ref - float(prev_close)
    elif prev_close:
        # No indicative open. The gap is UNKNOWN, not zero — persisting 0.0 here
        # would read downstream as "flat open confirmed" and silently invent
        # data the module promises never to invent. Left None so
        # expected_move_1m emits GAP_UNAVAILABLE.
        spot_ref = float(prev_close)
        spot_source = "PREV_CLOSE_FALLBACK"
        gap_pts = None
        inputs.setdefault("flags", []).append("SPOT_FALLBACK_PREV_CLOSE")
    inputs["spot"] = {"spotRef": spot_ref, "source": spot_source,
                      "prevClose": prev_close, "gapPts": gap_pts}
    if spot_ref is not None and prev_close is None:
        inputs.setdefault("flags", []).append("PREV_CLOSE_UNAVAILABLE")

    side = "CE" if direction == "UP" else ("PE" if direction == "DOWN" else None)
    dte_eff = _dte_effective(trading_date, expiry, params)

    # 4. One quotes call for all 10 legs: bid/ask/volume/prev-close premiums.
    leg_syms = [s.get(k) for s in strikes for k in ("ceSymbol", "peSymbol") if s.get(k)]
    leg_quotes = (await _call_broker(_quotes_map, leg_syms, timeout=QUOTES_TIMEOUT_SEC,
                                     label="leg_quotes", default={})) if leg_syms else {}
    inputs["quotes"] = {"requested": len(leg_syms), "received": len(leg_quotes)}

    # 5. Broker chain with Greeks (once/day; defensive — may be None).
    # A timeout here is NOT fatal: chain=None routes every leg to the computed
    # Black-Scholes path in _leg_greeks, exactly as an error response does.
    chain = (await _call_broker(fetch_option_chain_with_greeks, index_sym, 15,
                                timeout=CHAIN_TIMEOUT_SEC, label="chain_greeks",
                                default=None)
             if (side and spot_ref is not None) else None)
    inputs["chainGreeks"] = {"available": bool(chain and chain.get("strikes"))}

    # ATM IV: median strike of the ladder, prediction side leg.
    atm_iv, iv_source = None, None
    atm_strike = None
    ladder = sorted(float(s["strike"]) for s in strikes if s.get("strike"))
    if len(ladder) >= 3:
        atm_strike = ladder[len(ladder) // 2]
    if side and atm_strike is not None and spot_ref is not None:
        atm_row = next((s for s in strikes if float(s.get("strike", 0)) == atm_strike), None)
        atm_sym = (atm_row or {}).get("ceSymbol" if side == "CE" else "peSymbol")
        atm_ref_ltp = (leg_quotes.get(atm_sym) or {}).get("lp")
        g, iv_source, _ = _leg_greeks(chain, atm_strike, side, spot_ref, dte_eff,
                                      atm_ref_ltp, iv_spot=prev_close)
        if g:
            atm_iv = g.get("iv")

    # NO TRADE guards (ordered) — from the pure model.
    availability = {
        "strikes": bool(strikes),
        "spotRef": spot_ref is not None,
        "atmIv": atm_iv is not None and atm_iv > 0,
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
        payload.update({"status": "NO_TRADE", "noTradeReason": reason, "candidates": []})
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
        # Liquidity normalization across the 5 side legs.
        raw_legs = []
        for s in strikes:
            sym = s.get("ceSymbol" if side == "CE" else "peSymbol")
            q = leg_quotes.get(sym) or {}
            cl = (chain or {}).get("strikes", {}).get(float(s.get("strike", 0)), {}).get(side, {}) if chain else {}
            raw_legs.append({
                "row": s, "symbol": sym, "quote": q,
                "oi": cl.get("oi"), "volume": q.get("volume") or cl.get("volume"),
            })
        max_oi = max((l["oi"] for l in raw_legs if l["oi"]), default=None)
        max_vol = max((l["volume"] for l in raw_legs if l["volume"]), default=None)

        for leg in raw_legs:
            s = leg["row"]
            strike = float(s.get("strike", 0))
            q = leg["quote"]
            ref_ltp = q.get("lp")
            g, g_source, g_flags = _leg_greeks(chain, strike, side, spot_ref, dte_eff,
                                               ref_ltp, iv_spot=prev_close)
            if g is None:
                candidates.append({
                    "label": s.get("label"), "strike": strike, "symbol": leg["symbol"],
                    "viable": False, "rankMax": None, "rankRisk": None,
                    "flags": g_flags, "greeksSource": "UNAVAILABLE",
                })
                continue
            # Open-premium estimate: BS reprice at the indicative-open spot when
            # available (the chain path lacks it), else the prev-close LTP.
            premium_est = g.get("price")
            prem_flags: list[str] = []
            if premium_est is None:
                from app.ai_intel.forecast.greeks import greeks_from_market
                reprice = greeks_from_market(spot_ref, strike, g["iv"], dte_eff, side)
                premium_est = reprice.get("price") if reprice else None
            if premium_est is None:
                premium_est = ref_ltp
                prem_flags.append("PREMIUM_EST_PREV_CLOSE_LTP")
            bid, ask = q.get("bid"), q.get("ask")
            spread = (ask - bid) if (bid and ask and ask > bid > 0) else None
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
                "label": s.get("label"), "strike": strike, "symbol": leg["symbol"],
                "premiumOpenEst": round(premium_est, 2) if premium_est else None,
                "delta": round(g["delta"], 4), "gamma": round(g["gamma"], 6),
                "iv": round(g["iv"], 2), "oi": leg["oi"], "volume": leg["volume"],
                "spreadSource": "QUOTED" if spread is not None else "ESTIMATED",
                "greeksSource": g_source,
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
    })
    await upsert_prediction(payload)
    logger.warning(
        "OPENING_MOVE_DECISION | status=%s | reason=%s | index=%s | side=%s | "
        "maxMove=%s | riskAdj=%s | sigma=%s | mu=%s | ivSource=%s",
        payload["status"], reason, index, side, max_w, risk_w,
        payload["sigma1mPts"], payload["mu1mPts"], iv_source,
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
